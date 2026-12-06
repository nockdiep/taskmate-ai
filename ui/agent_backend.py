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
import time
from weakref import WeakValueDictionary
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pydantic import ValidationError

from agent.hitl import review_due, reviewer_allowed
from agent.ports import LLMUnavailableError, UserReply
from agent.runner import ThreadBusyError
from agent.routing import read_only_recommendation
from agent.state import AgentGraphState
from runtime import Runtime, StaticSessionDirectory, build_runtime
from runtime.wiring import DEFAULT_READ_TIMEOUT_S, PlaneReadSnapshotBridge
from plane import telemetry as plane_telemetry
from plane.read_failure import ReadFailure
from shared.models import (
    ActionStatus,
    ApproverRole,
    ErrorCode,
    SourceFeature,
    StopReason,
    ToolBudget,
    MemberSummary,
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
from shared.models import BUSINESS_TIMEZONE, SourceFeature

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
    'f02_sources': 'Văn bản biên bản F02 giữ server-side (SQLite trong data dir) cho F07 MEETING_SPAN; còn sau restart.',
    'f01': ('F01 Goal-to-Work (P1 basic) qua chat; Agent có thể tự gọi F03 cho từng hạng mục CREATE (§4.5) → '
            'RECOMMENDED, người dùng chọn ở F06; không gọi/F03 lỗi → để trống assignee.'),
}


def _llm_key_env() -> str:
    """Biến key của provider đang cấu hình (LLM_API_KEY cho anthropic, GEMINI_API_KEY cho gemini)."""
    from shared.config import llm_api_key_env
    try:
        return llm_api_key_env()
    except ValueError:  # LLM_PROVIDER sai: from_env đã báo lỗi cấu hình; ở đây chỉ để dựng thông điệp
        return 'LLM_API_KEY'


class UnavailableLLM:
    """LLMPort khi chưa cấu hình API key của provider: mọi lời gọi ném LLMUnavailableError → graph dừng
    LLM_UNAVAILABLE. Không sinh quyết định/trích xuất giả, không chuyển sang provider khác."""
    model_version = 'unconfigured'

    def _fail(self, *_: Any, **__: Any):
        raise LLMUnavailableError(f'{_llm_key_env()} chưa được cấu hình')

    route = extract_f05 = extract_f02 = _fail


@dataclass(frozen=True)
class AgentActor:
    """Danh bạ phiên phía server (đăng nhập giả lập): tài khoản TaskMate ↔ Plane member + vai trò TaskMate."""
    actor_id: str
    display_name: str
    project_id: str
    plane_member_id: str
    taskmate_role: ApproverRole
    scope: str = 'PROJECT_ADMIN'      # CHỈ HIỂN THỊ: 'WORKSPACE_OWNER' | 'PROJECT_ADMIN' (quyền = taskmate_role)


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


def f03_factory_from_env(index_owner=None):
    """F03 (RecommenderPort) cho runtime: F03RecommenderAdapter đọc members/Work Item qua CÙNG PlaneReadPort của runtime
    (f03.plane_source), hồ sơ kỹ năng từ SQLite TASKMATE_F03_SKILL_DB nếu có. Thiếu LLM_API_KEY → LLM_UNAVAILABLE.
    TASKMATE_F03=off → None (F03_UNAVAILABLE).

    WI-04: index_owner (runtime.f03_index.SharedLiveIndex) → mọi adapter dựng từ factory này (Agent reactive và Agent
    nền) dùng CHUNG một LiveIndex cho cùng index_dir. Mỗi lần gọi factory vẫn tạo adapter MỚI (cache/chẩn đoán riêng).
    None → hành vi cũ (mỗi adapter một LiveIndex)."""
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
            if index_owner is not None:
                live_index = index_owner.get(index_dir, semantic=semantic_on)   # dùng chung, lazy, single-flight
            else:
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
        self._alert_action_locks = WeakValueDictionary()
        self._exit = exit_stack
        self.llm_configured = llm_configured
        self.plane_live = plane_live
        self.write_label: str | None = None
        self._execution_audits = None
        self.v3: Any = None           # runtime.v3.V3Services (cờ V3.2); None/rỗng = hành vi V2
        self._gate: Any = None

    # ------------------------------------------------------------------ dựng từ môi trường

    @classmethod
    def from_env(cls) -> 'AgentBackend':
        """TASKMATE_UI_DATA_DIR (mặc định ./data/ui_agent), LLM_API_KEY (thiếu → LLM_UNAVAILABLE thật),
        TASKMATE_PLANE_MODE=mock|live (live cần PLANE_* + TASKMATE_PLANE_PROJECT_IDS — NOT VERIFIED),
        TASKMATE_UI_ACTORS_FILE (JSON danh bạ phiên; thiếu → danh bạ sandbox của Plane mock),
        TASKMATE_F03=off (tắt F03; mặc định bật), TASKMATE_F03_SKILL_DB (SQLite có bảng skill_profiles, tùy chọn)."""
        data_dir = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
        configure_diagnostic_log(data_dir)
        from agent.llm_factory import llm_configured as _llm_configured, make_agent_llm
        llm_configured = _llm_configured()  # key của LLM_PROVIDER (anthropic mặc định | gemini); provider sai → lỗi
        if llm_configured:
            llm: Any = make_agent_llm()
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
            # V3.2 (cờ, mặc định tắt): cache/sync/proactive. Không cờ nào bật → v3 rỗng, runtime y hệt V2.
            from runtime.v3 import InteractiveGate, background_analyzer_factory, build_v3, flag
            gate = InteractiveGate()
            if plane is None and any(flag(f) for f in ('TASKMATE_CACHE_ENABLED', 'TASKMATE_SYNC_ENABLED',
                                                         'TASKMATE_PROACTIVE_ENABLED')):
                from plane.mock_adapter import PlaneMockAdapter
                from runtime.wiring import FreshPlaneRead
                plane = FreshPlaneRead(lambda: PlaneMockAdapter('success'))

            def _project_ids() -> list[str]:
                if directory is not None:
                    try:
                        return sorted(directory.project_ids())
                    except Exception:  # noqa: BLE001 — chưa đọc được phạm vi: không sync gì (không đoán)
                        return []
                return sorted({a.project_id for a in actors})
            # WI-04: MỘT owner index F03 cho runtime này → Agent reactive và Agent nền dùng chung LiveIndex (đóng SAU
            # v3/runtime: callback đăng ký trước nên ExitStack gọi sau cùng).
            from runtime.f03_index import SharedLiveIndex
            from runtime.proactive_trace import ProactiveTrace
            index_owner = SharedLiveIndex()
            stack.callback(index_owner.close)
            f03_factory = f03_factory_from_env(index_owner)
            bg_trace = ProactiveTrace()             # gắn TraceStore của runtime sau khi build_runtime (lazy)
            v3 = build_v3(data_dir=data_dir, live_plane=plane, project_ids=_project_ids, interactive_busy=gate.busy,
                          analyzer_factory=(background_analyzer_factory(llm, f03_factory, trace=bg_trace,
                                                                        interactive_busy=gate.busy)
                                            if llm_configured else None), trace=bg_trace)
            stack.callback(v3.close)
            rt = build_runtime(data_dir=data_dir, llm=llm, sessions=sessions, plane=plane,
                               recommender_factory=f03_factory, executor_factory=hook.get('executor_factory'),
                               analysis_plane=v3.gateway)
            bg_trace.bind(rt.trace_store)
            gate.wrap(rt.runner)
            backend = cls(rt, actors, project_names=names, llm_configured=llm_configured, plane_live=plane_live,
                          directory=directory)
            backend.v3 = v3
            backend._gate = gate
            gate.wrap(backend, (*InteractiveGate.UI_READS, 'login_member', 'personnel_view', 'change_personnel_skill'))
            v3.start()
            backend._exit = stack.pop_all()
        backend.write_label = hook.get('write_label')
        backend._execution_audits = hook.get('audit_events')
        return backend

    def close(self) -> None:
        if self.v3 is not None:
            self.v3.close()           # dừng worker nền trước khi đóng runtime (idempotent qua _exit bên dưới)
            self.v3 = None
        self._conversations.close()
        self.runtime.close()
        if self._exit is not None:
            self._exit.close()

    def wiring_info(self) -> dict[str, str]:
        info = dict(self.runtime.wiring)
        info['ui_backend'] = 'AgentBackend (runtime thật)'
        info['llm'] = (info.get('llm', '?') if self.llm_configured
                       else f'NOT CONFIGURED ({_llm_key_env()}) → LLM_UNAVAILABLE')
        info['plane_read'] = ('LIVE (PlaneMCPReadAdapter, NOT VERIFIED)' if self.plane_live
                              else info.get('plane_read', 'MOCK'))
        info['plane_write'] = (getattr(self, 'write_label', None) or info.get('f08', 'F08')) \
            if self.runtime.executor is not None else 'NOT WIRED trong process UI (G07)'
        info['f02'] = ('REAL qua ô chat chung: Agent chọn REGISTER_MEETING_SOURCE → RUN_F02_EXTRACTION (nguồn lưu '
                       'server-side cho F07 MEETING_SPAN); API submit_meeting vẫn giữ')
        info['f01'] = 'REAL (P1 basic) qua ô chat chung → BUILD_PROPOSAL GOAL_TO_WORK; F03 cho lô chưa nối'
        if self.v3 is not None:
            info.update(self.v3.wiring())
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
        import time as _time
        directory = self._require_workspace()
        plane_dir = isinstance(directory, PlaneRoleDirectory)
        if plane_dir:
            projects, verified = directory.discovered_names()
            pids = sorted(projects)
        else:
            pids = sorted(directory.project_ids())
            verified = True
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='login-list') as pool:
            rosters = dict(zip(pids, pool.map(self._roster_or_none, pids)))
        owners = frozenset()
        if plane_dir:
            candidates = {mid for roster in rosters.values() for mid, member in (roster or {}).items()
                          if management_scope(member, workspace_owner=True) is not None}
            owners, roles_verified = directory.workspace_owner_evidence(candidates)
            verified = verified and roles_verified
        # Gợi ý THỨ TỰ cho đăng nhập: dự án có thành viên với vai trò TaskMate trong roster đầy đủ vừa đọc. Không cấp
        # quyền — login_member vẫn đọc roster mới.
        hints: dict[str, list[str]] = {}
        scopes: dict[str, set[str]] = {}
        for pid, roster in rosters.items():
            for mid, m in (roster or {}).items():
                scope = directory.scope_of(m, owners=owners) if plane_dir else None
                if scope is not None:
                    hints.setdefault(mid, []).append(pid)
                    scopes.setdefault(mid, set()).add(scope)
        now = _time.monotonic()
        with self._lock:
            store = self.__dict__.setdefault('_login_hints', {})
            for mid, hpids in hints.items():
                store[mid] = (now, tuple(hpids))
        names: dict[str, str] = {}
        for roster in rosters.values():
            for mid, m in (roster or {}).items():
                names.setdefault(mid, m.full_name or m.preferred_name)
        verified = verified and all(r is not None for r in rosters.values())
        # Nhãn vai trò hiển thị: vai trò cao nhất của thành viên theo role mapping hiện có (roster Plane đã đọc ở trên
        # hoặc danh bạ phiên). Một người có thể là Owner ở dự án này, Member ở dự án khác → hiển thị mức cao nhất.
        # Phạm vi MVP: chỉ Workspace Owner / Project Admin xuất hiện (Member/Guest không đăng nhập).
        roles: dict[str, set[ApproverRole]] = {}
        if plane_dir:
            roles = {mid: {ApproverRole.OWNER} for mid in scopes}
        else:
            for a in directory.managers():
                roles.setdefault(a.plane_member_id, set()).add(a.taskmate_role)
                scopes.setdefault(a.plane_member_id, set()).add(a.scope)
        options = []
        logins = directory.login_members(rosters, owners=owners) if plane_dir else directory.login_members(rosters)
        for mid, fallback in logins.items():
            if mid not in names:
                verified = False
            options.append(MemberOption(mid, names.get(mid) or fallback, _display_role(roles.get(mid)),
                                        _display_scope(scopes.get(mid))))
        return MemberLoginView(members=sorted(options, key=lambda m: m.full_name.casefold()),
                               names_verified=verified and directory.error is None,
                               source='plane' if isinstance(directory, PlaneRoleDirectory) else 'directory',
                               error=directory.error)

    def login_member(self, member_id: str, *, _snapshots: dict[str, PlaneReadSnapshotBridge] | None = None) -> str:
        """Cấp phiên member NGAY khi có bằng chứng hợp lệ theo RBAC hiện hành: roster Plane ĐẦY ĐỦ, đọc MỚI trong lần
        đăng nhập này, của một dự án đã discovery, có member active/eligible với vai trò dự án admin/contributor.

        - Đọc trước dự án đã thấy thành viên trong danh sách hiển thị (gợi ý thứ tự, không phải bằng chứng); thấy
          vai trò → cấp phiên, không đọc thêm. Các dự án còn lại đọc song song (≤3) tới khi có bằng chứng.
        - Một ngân sách thời gian chung (LOGIN_BUDGET_S); mỗi roster đọc tối đa một lần trong lần đăng nhập (bridge có
          retry theo nguyên nhân bên trong).
        - Không cấp quyền dự án: mở từng dự án vẫn xác minh lại roster (select_project / _access).
        - Thất bại → nguyên nhân cụ thể (429 + Retry-After / 401 / 403 / timeout / dữ liệu thiếu) trong thông điệp và
          details; roster đầy đủ đã đọc được chuyển cho Dashboard đầu tiên của phiên (LOGIN_HANDOFF_TTL_S)."""
        import time as _time
        from concurrent.futures import FIRST_COMPLETED, wait
        directory = self._require_workspace()
        if not member_id:
            raise BackendError(ErrorCode.NOT_FOUND, 'Chưa chọn thành viên.')
        if not isinstance(directory, PlaneRoleDirectory):
            option = next((m for m in self.list_login_members().members if m.member_id == member_id), None)
            if option is None:
                raise BackendError(ErrorCode.NOT_FOUND, LOGIN_SCOPE_MESSAGE)
            return self._members.create(member_id, option.full_name)

        t0 = _time.monotonic()
        deadline = t0 + LOGIN_BUDGET_S
        project_ids = directory.project_ids()
        if not project_ids:
            failure = getattr(directory, 'failure', None)
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                               login_failure_message(failure, what='danh sách dự án') if directory.error else
                               'Không có dự án nào trên Plane để xác minh danh tính.',
                               details=_failure_details(failure))
        with self._lock:
            hint_at, hinted = self.__dict__.get('_login_hints', {}).get(member_id, (float('-inf'), ()))
        hinted = [p for p in hinted if p in project_ids] if t0 - hint_at < LOGIN_HINT_TTL_S else []
        rest = [p for p in sorted(project_ids) if p not in hinted]
        snaps: dict[str, PlaneReadSnapshotBridge] = {}
        failures: list[ReadFailure] = []

        started = {pid: (_snapshots or {}).get(pid) or PlaneReadSnapshotBridge(self.runtime.plane, pid,
                                                                              deadline=deadline)
                   for pid in [*hinted, *rest]}

        def check(pid: str):
            snap = started[pid]
            return pid, snap, self._roster_or_none(pid, snap)

        def accept(pid, snap, roster):
            if roster is None:
                f = snap.failure('list_members')
                failures.append(f or ReadFailure('incomplete_unknown', ErrorCode.PAGINATION_INCOMPLETE))
                return None
            snaps[pid] = snap
            member = roster.get(member_id)
            return member if directory.role_of(member) is not None else None

        granted = None
        used: set[str] = set()
        for pid in hinted:                                   # thường chỉ một dự án → một lần đọc roster
            used.add(pid)
            granted = accept(*check(pid))
            if granted is not None or _time.monotonic() >= deadline:
                break
        if granted is None and rest and _time.monotonic() < deadline:
            pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='login')
            try:
                futures = {pool.submit(check, pid): pid for pid in rest}
                pending = set(futures)
                while pending and granted is None:
                    done, pending = wait(pending, timeout=max(0.0, deadline - _time.monotonic()) + 1.0,
                                         return_when=FIRST_COMPLETED)
                    if not done:
                        break
                    for fut in done:
                        found = accept(*fut.result())
                        granted = granted or found
            finally:
                pool.shutdown(wait=False, cancel_futures=True)  # đã đủ bằng chứng: không chờ dự án còn lại
            used.update(pid for fut, pid in futures.items() if not fut.cancelled())
        if _snapshots is not None:
            _snapshots.update(snaps)
        self._log_login('login', member_id, t0, granted=granted is not None, failures=failures,
                        read=len(snaps) + len(failures))
        if granted is not None:
            token = self._members.create(member_id, granted.full_name or granted.preferred_name)
            # Handoff: snapshot của MỌI dự án đã bắt đầu đọc (kể cả đang đọc dở — single-flight trong bridge: overview
            # chờ lần đọc đó thay vì đọc lại). Dự án chưa bắt đầu → overview tự đọc.
            with self._lock:
                self.__dict__.setdefault('_login_handoff', {})[token] = (
                    _time.monotonic(), {pid: started[pid] for pid in used})
            return token
        if failures:
            worst = _worst_failure(failures)
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                               'Chưa xác minh được danh tính từ Plane. ' + login_failure_message(worst),
                               details=_failure_details(worst))
        raise BackendError(ErrorCode.NOT_FOUND, LOGIN_SCOPE_MESSAGE)

    def _take_login_handoff(self, member_token: str | None) -> dict[str, PlaneReadSnapshotBridge] | None:
        import time as _time
        with self._lock:
            item = self.__dict__.get('_login_handoff', {}).pop(member_token, None)
        if item is None or _time.monotonic() - item[0] > LOGIN_HANDOFF_TTL_S:
            return None
        # Chỉ roster đã đọc đủ / đang đọc; roster lỗi trong lần đăng nhập → overview đọc lại bằng ngân sách riêng.
        return {pid: snap for pid, snap in item[1].items() if snap.roster_reusable()}

    def _log_login(self, stage: str, member_id: str, t0: float, **extra: Any) -> None:
        """Telemetry AN TOÀN của luồng đăng nhập/overview: thời gian từng chặng đọc Plane trong khoảng [t0, now] (gồm
        cả lần đọc của worker nền chạy song song — other_threads), số roster đã đọc, nguyên nhân lỗi. Không dữ liệu."""
        import logging
        import time as _time
        events = plane_telemetry.since(t0)
        summary = plane_telemetry.summary(events, own=('login', 'overview-read', threading.current_thread().name))
        failures = extra.pop('failures', None) or []
        info = {'stage': stage, 'member': member_id[:8], 'total_ms': int((_time.monotonic() - t0) * 1000),
                'plane': summary, 'failures': [f'{f.code.value}:{f.reason}' for f in failures], **extra}
        with self._lock:
            self.__dict__.setdefault('login_telemetry', []).append(info)
            del self.login_telemetry[:-20]
        logging.getLogger(__name__).info('login telemetry %s', info)

    def _access(self, member_id: str, project_id: str,
                snap: PlaneReadSnapshotBridge | None = None) -> tuple[str, AgentActor | None, Any]:
        """('OK', entry, member) | ('UNVERIFIED', None, None) | ('DENIED', None, None) — đọc roster Plane MỚI."""
        roster = self._roster_or_none(project_id, snap)
        if roster is None:
            self._forget_scope(member_id, project_id)
            return 'UNVERIFIED', None, None
        member = roster.get(member_id)
        if member is None or member.status != 'active':
            self._forget_scope(member_id, project_id)
            return 'DENIED', None, None
        entry = self._directory.entry(member_id, project_id, member=member)
        if entry is None:
            self._forget_scope(member_id, project_id)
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
        rec = self._members.get(member_token)
        if rec is not None:
            (getattr(self, '_verified_scopes', None) or {}).pop(rec.member_id, None)
            (getattr(self, '_owner_scopes', None) or {}).pop(rec.member_id, None)
            with self._lock:
                self.__dict__.get('_served_alerts', {}).pop(rec.session_id, None)
        self._members.revoke(member_token)

    def list_my_projects(self, member_token: str | None) -> MyProjectsView:
        """Dự án của tôi: chỉ project member có vai trò TaskMate theo directory VÀ có trong roster Plane ĐẦY ĐỦ, active.
        Roster đọc thiếu/lỗi → project vào `unverified` (không mở được — fail closed)."""
        directory = self._require_workspace()
        rec = self._member(member_token)
        plane_names, names_complete = self._plane_project_names(rec.member_id)
        ok, unverified = [], []
        pids = sorted(directory.candidate_projects(rec.member_id))

        def access(pid):
            snap = PlaneReadSnapshotBridge(self.runtime.plane, pid)
            return self._access(rec.member_id, pid, snap)

        with ThreadPoolExecutor(max_workers=3) as pool:
            verified = list(pool.map(access, pids))
        for pid, (status, entry, member) in zip(pids, verified):
            name = plane_names.get(pid) or self._project_name(pid)
            if status == 'UNVERIFIED':
                known = directory.entry(rec.member_id, pid) if isinstance(directory, ActorDirectory) else None
                unverified.append(MyProject(pid, name, known.taskmate_role if known else ApproverRole.MEMBER,
                                            note='Chưa đọc đủ danh sách thành viên trên Plane.'))
            elif status == 'OK':
                ok.append(MyProject(pid, name, entry.taskmate_role, plane_role=member.role, scope=entry.scope))
        self._remember_scope(rec.member_id, {p.project_id: p.name for p in ok},
                             owner_pids={p.project_id for p in ok if p.scope == SCOPE_WORKSPACE_OWNER})
        return MyProjectsView(member=MemberOption(rec.member_id, rec.full_name),
                              projects=sorted(ok, key=lambda p: p.name.casefold()), unverified=unverified,
                              names_complete=names_complete, directory_error=directory.error)

    def select_project(self, member_token: str | None, project_id: str) -> str:
        """Xác lập project context PHÍA SERVER sau khi kiểm tra quyền (đọc lại roster Plane ngay lúc này).
        Trả session token của project; quay lại project đã mở → dùng lại đúng phiên cũ (giữ chat/thread/đề xuất);
        vai trò đổi trên Plane → cập nhật vai trò hiển thị của phiên, F07/F08 luôn tự đọc lại vai trò hiện hành."""
        rec, entry, member, _ = self._verify_project(member_token, project_id)
        plane_names, _ = self._plane_project_names(rec.member_id)
        return self._project_session(rec, project_id, entry, member, plane_names.get(project_id))

    def _verify_project(self, member_token, project_id):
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
        snap = PlaneReadSnapshotBridge(self.runtime.plane, project_id)
        status, entry, member = self._access(rec.member_id, project_id, snap)
        if status == 'UNVERIFIED':
            failure = snap.failure('list_members')
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                               'Không thể xác minh đầy đủ danh sách thành viên Plane của dự án; tạm thời chưa mở được. '
                               + login_failure_message(failure), details=_failure_details(failure))
        if status != 'OK':
            raise BackendError(ErrorCode.FORBIDDEN, 'Bạn không (còn) là thành viên có quyền của dự án này trên Plane.',
                               policy_rule_id='F07-SCOPE-001')
        return rec, entry, member, snap

    def _project_session(self, rec, project_id, entry, member, name=None):
        ctx = ActorContext(actor_id=entry.actor_id, display_name=rec.full_name, project_id=project_id,
                           project_name=name or self._project_name(project_id),
                           plane_member_id=rec.member_id, taskmate_role=entry.taskmate_role,
                           plane_role=member.role or 'unknown', scope=entry.scope)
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
    def login_member_with_overview(
        self, member_id: str
    ) -> tuple[str, 'WorkspaceOverview']:
        # Không prefetch roster mọi dự án nữa: đăng nhập dừng ở bằng chứng đầu tiên; overview dùng lại roster đã đọc
        # trong lần đăng nhập (handoff) và chỉ đọc các dự án còn lại. UI mới gọi login_member rồi tải overview SAU.
        token = self.login_member(member_id)
        try:
            overview = self.workspace_overview_views(token)
        except Exception:
            self.logout_member(token)
            raise

        return token, overview
    def workspace_overview_views(
    self,
    member_token: str | None,
    *,
    _snapshots: dict[str, PlaneReadSnapshotBridge] | None = None,
) -> 'WorkspaceOverview':
        """READ-ONLY (Dashboard tổng hợp, workspace mode): ảnh đọc Work Item của MỌI dự án member được phép truy cập.

        Quyền từng dự án kiểm tra ĐÚNG như select_project (directory ∩ roster Plane đọc lại ngay — `_access`); dự án
        chưa xác minh được → `unverified`, không đọc Work Item. KHÔNG tạo phiên project, KHÔNG đổi project đang hoạt
        động, KHÔNG chạy Agent/F03/RAG, KHÔNG ghi. Kết quả chỉ để hiển thị — không dùng để cấp quyền."""
        import time as _time
        t0 = _time.monotonic()
        directory = self._require_workspace()
        rec = self._member(member_token)
        handoff = None
        if _snapshots is None:
            _snapshots = handoff = self._take_login_handoff(member_token)   # roster vừa đọc khi đăng nhập (≤30s)
        self._refresh_review_store()
        plane_names, names_complete = self._plane_project_names(rec.member_id)
        entries, unverified = [], []
        pids = sorted(directory.candidate_projects(rec.member_id))
        generations = self.dashboard_generations(pids)
        # Lần đầu, roster chưa đọc phải tải cả membership REST và hồ sơ workspace trong cùng một lượt.
        roster_timeout = FIRST_OVERVIEW_ROSTER_TIMEOUT_S if handoff is not None else DEFAULT_READ_TIMEOUT_S

        def read(pid: str):
            # Chỉ phần đọc Plane chạy song song (giới hạn 3 luồng); quyền vẫn xác minh từng dự án bằng roster mới.
            snap = (_snapshots or {}).get(pid) or PlaneReadSnapshotBridge(
                self.runtime.plane, pid, timeout_s=roster_timeout)
            status, entry, member = self._access(rec.member_id, pid, snap)
            view = None
            if status == 'OK':
                ctx = ActorContext(actor_id=entry.actor_id, display_name=rec.full_name, project_id=pid,
                                   project_name=plane_names.get(pid) or self._project_name(pid),
                                   plane_member_id=rec.member_id, taskmate_role=entry.taskmate_role,
                                   plane_role=member.role or 'unknown', scope=entry.scope)
                # Quyền đã xác minh bằng roster LIVE (snap); dữ liệu hiển thị đọc qua cache nếu bật (V3.2 §6).
                # Lần đầu, Work Item dùng ngân sách đọc thông thường, độc lập với thời hạn đọc roster.
                data = self._cache_bridge(pid) or (PlaneReadSnapshotBridge(self.runtime.plane, pid)
                                                   if handoff is not None else snap)
                view = self._workspace_dashboard_view(ctx, data, roster=snap)
            return status, entry, member, view, snap.failure('list_members')

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='overview-read') as pool:
            reads = dict(zip(pids, pool.map(read, pids)))
        for pid in pids:
            name = plane_names.get(pid) or self._project_name(pid)
            status, entry, member, view, failure = reads[pid]
            if status == 'UNVERIFIED':
                unverified.append(MyProject(pid, name, ApproverRole.MEMBER,
                                            note=login_failure_message(failure) if failure else
                                            'Chưa đọc đủ danh sách thành viên trên Plane.'))
                continue
            if status != 'OK':
                continue
            entries.append(ProjectOverviewEntry(
                project=MyProject(pid, name, entry.taskmate_role, plane_role=member.role, scope=entry.scope),
                view=view, pending_reviews=self._pending_count_for_project(pid)))   # SQLite/checkpoint: tuần tự
        self._remember_scope(rec.member_id, {e.project.project_id: e.project.name for e in entries},
                             owner_pids={e.project.project_id for e in entries
                                         if e.project.scope == SCOPE_WORKSPACE_OWNER})
        self._log_login('overview', rec.member_id, t0, projects=len(pids), reused=len(_snapshots or {}),
                        unverified=len(unverified))
        visible_projects = {e.project.project_id for e in entries} | {p.project_id for p in unverified}
        return WorkspaceOverview(member=MemberOption(rec.member_id, rec.full_name), entries=entries,
                                 unverified=unverified, names_complete=names_complete,
                                 directory_error=directory.error, fetched_at=datetime.now(timezone.utc),
                                 generations={pid: gen for pid, gen in generations.items() if pid in visible_projects})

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
        # Workspace mode: MỌI lần dựng trang / gọi backend bằng token dự án đều xác minh lại quyền (roster mới + phạm vi
        # MVP), kể cả Plane MOCK — token cũ không giữ quyền sau khi bị thu hồi / hạ xuống Member.
        if self.plane_live or self._directory is not None:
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

    def _context(self, actor: ActorContext, snap: PlaneReadSnapshotBridge | None = None, *,
                 display: PlaneReadSnapshotBridge | None = None):
        """Dữ liệu HIỂN THỊ của một lần dựng trang. Reviewer ở đây chỉ để vẽ nút duyệt: tái dùng `snap` thay vì đọc lại
        roster; quyết định thật (submit_review_decisions) vẫn dựng reviewer bằng bản đọc Plane mới.
        display: bản đọc snapshot cache (V3.2) của CÙNG lần dựng trang, sau khi `snap` đã kiểm quyền live — chỉ để lấy
        TÊN cycle hiển thị (không thêm một lời gọi Plane live cho dữ liệu đã có trong snapshot)."""
        snap = snap or self._snapshot(actor)
        members = {m.member_id: m.preferred_name for m in snap.list_members().items}
        cycles = {c.id: c.name for c in (display or snap).list_cycles().items}
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id, snapshot=snap)
        except PermissionError:
            reviewer = None   # chỉ ẩn nút duyệt; quyết định thật luôn xác minh lại (submit_review_decisions)
        return snap, members, cycles, reviewer

    def dashboard_views(
        self,
        token: str | None,
        *,
        include_plane_writes: bool = True,
    ) -> tuple[WorkItemsView, ResultView, ReviewView]:
        """Dựng ba view trên cùng snapshot Plane của lần tải trang."""
        actor, _, _ = self._ctx(token)
        snap = self._snapshot(actor)
        self._refresh_review_store()
        cached = self._cache_bridge(actor.project_id)     # V3.2: danh sách Work Item từ cache; quyền/review vẫn live

        return (
            self._work_items_view(actor, cached or snap, roster=snap),
            self._result_view(
                actor,
                snap,
                refresh=False,
                include_plane_writes=include_plane_writes,
                display=cached,
            ),
            self._review_view(actor, snap, refresh=False, display=cached),
        )

    def dashboard_generations(self, project_ids: Iterable[str]) -> dict[str, str | None]:
        """Return active generation IDs for invalidating Dashboard display data."""
        gateway = getattr(self.v3, 'gateway', None)
        if gateway is None:
            return {}
        return {pid: info['generation_id'] if (info := gateway.store.snapshot_info(gateway.workspace, pid)) else None
                for pid in project_ids}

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

    def _review_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge, *, refresh: bool = True,
                     display: PlaneReadSnapshotBridge | None = None) -> ReviewView:
        if refresh:
            self._refresh_review_store()
        now = datetime.now(timezone.utc)
        snap, members, cycles, reviewer = self._context(actor, snap, display=display)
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
        # Bản đọc Plane MỚI của chính request quyết định này (không dùng lại bản đọc của lần dựng trang): vai trò
        # TaskMate và vai trò Plane cùng xác minh trên một lần đọc roster thay vì hai.
        fresh = PlaneReadSnapshotBridge(self.runtime.plane, actor.project_id, timeout_s=self.runtime.read_timeout_s)
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id, snapshot=fresh)
        except PermissionError as exc:
            if getattr(self._directory, 'error', None) or not fresh.list_members().complete:
                # Không đọc đủ roster/phạm vi: chưa XÁC MINH được, không kết luận là không có quyền (vẫn fail closed).
                raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                                   'Tạm thời chưa xác minh được quyền duyệt từ Plane. Vui lòng thử lại.') from exc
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
        snap = self._snapshot(actor)
        return self._result_view(actor, snap, display=self._cache_bridge(actor.project_id))

    def _result_view(
        self,
        actor: ActorContext,
        snap: PlaneReadSnapshotBridge,
        *,
        refresh: bool = True,
        include_plane_writes: bool = True,
        display: PlaneReadSnapshotBridge | None = None,
    ) -> ResultView:
        if refresh:
            self._refresh_review_store()
        now = datetime.now(timezone.utc)
        snap, members, cycles, reviewer = self._context(actor, snap, display=display)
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

        if include_plane_writes:
            for av in views:
                ex = av.execution
                if (
                    ex is None
                    or not ex.plane_work_item_id
                    or ex.readback is None
                    or ex.readback.confirmed is not True
                    or ex.readback.plane_work_item_id != ex.plane_work_item_id
                ):
                    continue

                item = snap.get_work_item(ex.plane_work_item_id).item

                if (
                    item
                    and item.work_item_id == ex.plane_work_item_id
                    and item.project_id == actor.project_id
                ):
                    writes.append((av.action.action_id, item))
        events.sort(key=lambda e: e.occurred_at)
        return ResultView(actor=actor, actions=views, status_counts=dict(Counter(v.action.status.value for v in views)),
                          audit_events=sorted(audits, key=lambda e: e.occurred_at), trace_events=_dedupe(events),
                          batch_summaries=batches, plane_writes=writes)

    def list_project_members(self, token: str | None) -> list[MemberSummary]:
        actor, _, _ = self._ctx(token)
        roster = self._roster_or_none(actor.project_id, self._snapshot(actor))
        if roster is None:
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE, 'Chưa tải được đầy đủ danh sách thành viên Plane.')
        return list(roster.values())

    def personnel_view(self, member_token, *, project_id=None):
        """Load profiles only for members of projects verified in this request."""
        from ui.services.personnel_store import list_skills_for_members

        rec = self._member(member_token)
        directory = self._require_workspace()
        members = {}
        editable_projects = set()
        incomplete = False
        project_ids = [project_id] if project_id is not None else sorted(directory.candidate_projects(rec.member_id))

        def verify(pid):
            try:
                _, entry, _, snap = self._verify_project(member_token, pid)
            except BackendError as exc:
                if project_id is not None or exc.error.code == ErrorCode.AUTH_FAILED:
                    raise
                return None
            return entry, self._roster_or_none(pid, snap)

        if len(project_ids) > 1:
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix='personnel') as pool:
                verified = list(pool.map(verify, project_ids))
        else:
            verified = list(map(verify, project_ids))

        for pid, result in zip(project_ids, verified):
            if result is None:
                incomplete = True
                continue
            entry, roster = result
            members.update(roster or {})
            if entry.scope == SCOPE_WORKSPACE_OWNER:
                editable_projects.add(pid)

        path = Path(__file__).resolve().parents[1] / "data/ui_live_review/workspace-chuyen-de-thuc-te/f03/f03_index.sqlite3"
        profiles = list_skills_for_members(path, members)
        return list(members.values()), profiles, editable_projects, incomplete

    def personnel_skills(self, member_token, project_id, member_id):
        from pathlib import Path
        from ui.services.personnel_store import list_skills

        path = (
            Path(__file__).resolve().parents[1]
            / "data/ui_live_review/workspace-chuyen-de-thuc-te/f03/f03_index.sqlite3"
        )

        _, _, _, snap = self._verify_project(
            member_token, project_id
        )
        roster = self._roster_or_none(project_id, snap)

        if roster is None or member_id not in roster:
            raise BackendError(
                ErrorCode.FORBIDDEN,
                "Không xác minh được quyền xem hồ sơ."
            )

        if not path.is_file():
            raise ValueError("Không tìm thấy SQLite kỹ năng.")

        return [
            p.model_copy(update={
                "evidence": [
                    e for e in p.evidence
                    if e.project_id in (None, project_id)
                ]
            })
            for p in list_skills(path, member_id)
        ]

    def require_personnel_editor(self, member_token, project_id, member_id):
        profile_scope = getattr(self.runtime.plane, 'fresh_profile_scope', nullcontext)
        with profile_scope():
            _, entry, _, snap = self._verify_project(member_token, project_id)
        roster = self._roster_or_none(project_id, snap)

        if (
            entry.scope != SCOPE_WORKSPACE_OWNER
            or roster is None
            or member_id not in roster
        ):
            raise BackendError(
                ErrorCode.FORBIDDEN,
                "Không có quyền sửa hồ sơ."
            )
        return roster[member_id]

    def change_personnel_skill(
        self, member_token, project_id, member_id,
        *, skill_id=None, skill="",
        level="UNSPECIFIED", note="", delete=False
    ):
        from ui.services.personnel_store import save_skill, delete_skill

        path = (
            Path(__file__).resolve().parents[1]
            / "data/ui_live_review/workspace-chuyen-de-thuc-te/f03/f03_index.sqlite3"
        )
        member = self.require_personnel_editor(member_token, project_id, member_id)

        if not path.is_file():
            raise ValueError("Không tìm thấy SQLite kỹ năng.")

        if delete:
            delete_skill(path, member_id, skill_id)
        else:
            if not skill.strip():
                raise ValueError("Nhập tên kỹ năng.")

            save_skill(
                path, member,
                skill, level, note, skill_id
            )
    def get_work_items_view(self, token: str | None) -> WorkItemsView:
        actor, _, _ = self._ctx(token)
        snap = self._snapshot(actor)    # WI-01: quyền LIVE trước khi đọc cache (như dashboard_views); lỗi → raise
        cached = self._cache_bridge(actor.project_id)
        return self._work_items_view(actor, cached or snap, roster=snap)

    def _cache_bridge(self, project_id: str) -> PlaneReadSnapshotBridge | None:
        """V3.2 §6: bản đọc Dashboard/Work Items qua CachedPlaneRead (PREFER_LOCAL) — CHỈ dùng sau khi scope đã xác
        minh live (phiên project tạo bằng select_project / _access đọc roster live). Không dùng cho quyền/F07/F08."""
        gateway = getattr(self.v3, 'gateway', None)
        if gateway is None:
            return None
        return PlaneReadSnapshotBridge(gateway, project_id, timeout_s=self.runtime.read_timeout_s)

    # ------------------------------------------------------------------ V3.2 cảnh báo chủ động

    @property
    def alerts_enabled(self) -> bool:
        return getattr(self.v3, 'alerts', None) is not None

    VERIFIED_SCOPE_TTL_S = float(os.getenv('TASKMATE_SCOPE_VIEW_TTL_S') or 0.0)
    """Mặc định 0 = MỌI lần tải danh sách cảnh báo đều kiểm quyền live theo roster Plane (RBAC: không phục vụ dữ liệu
    cảnh báo khi chưa xác minh quyền). >0 chỉ là tùy chọn vận hành có chủ đích (opt-in) để giảm lượt đọc roster, chấp
    nhận khe hở tối đa = TTL sau khi quyền bị thu hồi; mọi lần kiểm live thấy DENIED/UNVERIFIED loại dự án ngay."""

    def _forget_scope(self, member_id: str, project_id: str) -> None:
        hit = (getattr(self, '_verified_scopes', None) or {}).get(member_id)
        if hit is not None and project_id in hit[1]:
            scope = dict(hit[1])
            scope.pop(project_id, None)
            self._verified_scopes[member_id] = (hit[0], scope)
        owners = getattr(self, '_owner_scopes', None) or {}
        if project_id in owners.get(member_id, frozenset()):
            owners[member_id] = owners[member_id] - {project_id}

    def _remember_scope(self, member_id: str, scope: dict[str, str], *, owner_pids: set[str] | None = None) -> None:
        import time as _time
        cache = getattr(self, '_verified_scopes', None)
        if cache is None:
            cache = self._verified_scopes = {}
        cache[member_id] = (_time.monotonic(), dict(scope))
        owners = getattr(self, '_owner_scopes', None)   # dự án lần kiểm LIVE gần nhất xác nhận là phạm vi Workspace
        if owners is None:                              # Owner — chỉ cho _synced_access (chỉ có thể BỚT quyền)
            owners = self._owner_scopes = {}
        owners[member_id] = frozenset(owner_pids or ())

    def _alert_scope(self, member_token: str | None, *, for_view: bool = False) -> tuple[Any, dict[str, str]]:
        """Phạm vi cảnh báo = dự án member có quyền theo roster Plane đọc LIVE (cache dữ liệu không cấp quyền).
        Dự án chưa xác minh được → không hiện cảnh báo của dự án đó (fail closed).

        for_view=True (chỉ danh sách để XEM): dùng lại phạm vi đã kiểm live trong VERIFIED_SCOPE_TTL_S gần nhất (đăng
        nhập / tổng quan / Dự án của tôi) thay vì đọc lại roster mọi dự án ở mỗi lần mở trang. Mọi THAO TÁC (đánh dấu,
        ẩn, phân tích lại, lập đề xuất) gọi với for_view=False → luôn kiểm live ngay lúc bấm."""
        import time as _time
        if not self.alerts_enabled:
            raise BackendError(ErrorCode.FORBIDDEN, 'Tính năng cảnh báo chưa bật (TASKMATE_PROACTIVE_ENABLED).')
        rec = self._member(member_token)
        if for_view:
            hit = (getattr(self, '_verified_scopes', None) or {}).get(rec.member_id)
            if hit is not None and _time.monotonic() - hit[0] < self.VERIFIED_SCOPE_TTL_S:
                return rec, dict(hit[1])
        view = self.list_my_projects(member_token)
        return rec, {p.project_id: p.name for p in view.projects}

    def list_alerts(self, member_token: str | None, *, project_id: str | None = None,
                    visibility: str = 'ALL') -> dict[str, Any]:
        """NHÓM cảnh báo (một Work Item = một nhóm gồm các rủi ro P01/P02/P07; P03 nhóm riêng) trong phạm vi dự án mà
        member có quyền theo roster Plane đọc LIVE (_alert_scope). Mặc định trả cả nhóm đang ẩn (cờ 'hidden') để UI lọc
        Đang hiển thị / Đã ẩn / Tất cả tại chỗ. Phạm vi đã kiểm ở lần này được ghi nhớ cho alert_activity."""
        rec, scope = self._alert_scope(member_token, for_view=True)
        pids = [project_id] if project_id else list(scope)
        pids = [p for p in pids if p in scope]
        rows = self._decorate_groups(self.v3.alerts.list_groups(self.v3.workspace, pids, rec.member_id,
                                                                visibility=visibility), scope)
        with self._lock:                 # phạm vi đã kiểm quyền LIVE ở lần tải này → alert_activity chỉ trả trạng thái của nó
            self.__dict__.setdefault('_served_alerts', {})[rec.session_id] = (
                frozenset(r['alert_id'] for r in rows), dict(scope))
        return {'alerts': rows, 'projects': scope, 'last_sync_at': self._last_sync_at(frozenset(scope))}

    def _decorate_groups(self, rows: list[dict[str, Any]], scope: dict[str, str]) -> list[dict[str, Any]]:
        """Thêm tên dự án, tên thành viên (snapshot đã đồng bộ), thời điểm dữ liệu và job phân tích hiện hành."""
        now = datetime.now(timezone.utc)
        projects = {r['project_id'] for r in rows}
        names = {p: self._snapshot_member_names(p) for p in projects}
        store = getattr(self.v3, 'sync_store', None)
        heads = {p: store.snapshot_info(self.v3.workspace, p) for p in projects} if store else {}
        for r in rows:
            r['project_name'] = scope.get(r['project_id'], r['project_id'])
            r['member_names'] = names.get(r['project_id'], {})
            info = heads.get(r['project_id'])
            r['snapshot_as_of'] = info['observed_at'] if info else None
            r['analysis_job'] = self._alert_job(r, now)
        return rows

    def alert_activity(self, member_token: str | None, *, alert_ids: list[str] | None = None) -> dict[str, Any]:
        """READ-ONLY, CHỈ store nội bộ (SQLite kho cảnh báo / kho đồng bộ) — KHÔNG đọc Plane, KHÔNG gọi LLM (để UI tự cập
        nhật mỗi vài giây).

        Phạm vi: chỉ các dự án mà list_alerts đã kiểm quyền LIVE cho phiên này ở lần tải gần nhất; roster ĐÃ ĐỒNG BỘ chỉ
        có thể BỚT quyền (bị loại → dự án nằm trong revoked_projects, không trả gì của dự án đó).
        - 'groups' (chỉ khi alert_ids=None): danh sách nhóm cảnh báo hiện hành (nội dung đã kiểm chứng) của các dự án
          'content_projects' — roster đồng bộ vẫn cho member vai trò TaskMate → UI tự cập nhật danh sách (nhóm mới /
          đã đóng) mà không cần tải lại.
        - 'alerts': trạng thái của các nhóm đã trả ở lần tải gần nhất (dự án chưa có snapshot roster → chỉ mã trạng thái).
        - 'analyzing': nhóm Agent nền ĐANG thực sự phân tích (job RUNNING còn lease) trong phạm vi — kèm tên công việc.
        - 'last_sync_at': lần đồng bộ thành công gần nhất của các dự án trong phạm vi."""
        rec = self._member(member_token)
        if not self.alerts_enabled:
            raise BackendError(ErrorCode.FORBIDDEN, 'Tính năng cảnh báo chưa bật (TASKMATE_PROACTIVE_ENABLED).')
        with self._lock:
            served_ids, served_scope = self.__dict__.get('_served_alerts', {}).get(rec.session_id, (frozenset(), {}))
        served_projects = frozenset(served_scope)
        ids = [a for a in (alert_ids if alert_ids is not None else served_ids) if a in served_ids]
        now = datetime.now(timezone.utc)
        access = {pid: self._synced_access(rec.member_id, pid) for pid in served_projects}
        allowed = frozenset(pid for pid in served_projects if access.get(pid) != 'REVOKED')
        verified = sorted(pid for pid in served_projects if access.get(pid) == 'OK')
        alerts: dict[str, dict[str, Any]] = {}
        for aid in ids:
            row = self.v3.alerts.get_group(aid)
            if row is not None and access.get(row['project_id']) == 'REVOKED':
                continue                 # roster đồng bộ mới nhất không còn quyền: không trả gì (UI yêu cầu tải lại)
            if row is None or row['status'] != 'OPEN':
                alerts[aid] = {'analysis_status': None, 'open': False, 'job': None}
                continue
            alerts[aid] = {'analysis_status': row['analysis_status'], 'open': True, 'job': self._alert_job(row, now),
                           'updated_at': row.get('updated_at')}
            if access.get(row['project_id']) == 'OK':
                alerts[aid]['analysis'] = row.get('analysis')     # nội dung (đã kiểm chứng) để thẻ tự hiển thị
        groups = None
        if alert_ids is None:
            groups = self._decorate_groups(self.v3.alerts.list_groups(self.v3.workspace, verified, rec.member_id,
                                                                      visibility='ALL'), served_scope)
        rows = _read_only_rows(self.v3.alerts.path, "SELECT alert_id, last_analysis_started_at FROM analysis_jobs WHERE "
                               "state='RUNNING' AND lease_until>?", (now.isoformat(),))
        analyzing = []
        for gid, started in rows:
            group = self.v3.alerts.get_group(gid)
            if group is not None and group['status'] == 'OPEN' and group['project_id'] in allowed:
                title = group.get('title') if access[group['project_id']] == 'OK' else None
                analyzing.append({'alert_id': gid, 'project_id': group['project_id'], 'title': title,
                                  'started_at': _parse_dt(started)})
        return {'at': now, 'alerts': alerts, 'groups': groups, 'content_projects': verified, 'analyzing': analyzing,
                'last_sync_at': self._last_sync_at(allowed),
                'revoked_projects': sorted(p for p, v in access.items() if v == 'REVOKED')}

    def _synced_access(self, member_id: str, project_id: str) -> str:
        """Kiểm tra THU HỒI quyền bằng roster mà Sync đã đồng bộ (store nội bộ — không đọc Plane): 'OK' (member còn
        vai trò TaskMate theo đúng quy tắc taskmate_role_from_plane) | 'REVOKED' | 'UNKNOWN' (chưa có snapshot).
        Chỉ có thể BỚT quyền: quyền gốc vẫn là lần kiểm live lúc tải danh sách (list_alerts)."""
        store = getattr(self.v3, 'sync_store', None)
        if store is None:
            return 'UNKNOWN'
        try:
            members, info = store.entities(self.v3.workspace, project_id, 'MEMBER')
        except Exception:  # noqa: BLE001 — không xác định được → chỉ trả mã trạng thái
            return 'UNKNOWN'
        if info is None:
            return 'UNKNOWN'
        row = next((m for m in members if m.get('member_id') == member_id), None)
        if row is None:
            return 'REVOKED'
        from types import SimpleNamespace
        owner_ok = project_id in (getattr(self, '_owner_scopes', None) or {}).get(member_id, frozenset())
        # Workspace Owner: chỉ khi lần kiểm LIVE gần nhất đã xác nhận (roster đồng bộ không mang vai trò workspace).
        ok = taskmate_role_from_plane(SimpleNamespace(**row), workspace_owner=owner_ok) is not None
        return 'OK' if ok else 'REVOKED'

    def _last_sync_at(self, project_ids: frozenset[str]) -> datetime | None:
        """Lần đồng bộ Plane thành công gần nhất (head của Sync) trong các dự án được phép; chưa có → None."""
        store = getattr(self.v3, 'sync_store', None)
        if store is None:
            return None
        lasts = [_parse_dt((store.head(self.v3.workspace, pid) or {}).get('last_success_at'))
                 for pid in sorted(project_ids)]
        lasts = [t for t in lasts if t is not None]
        return max(lasts) if lasts else None

    def _snapshot_member_names(self, project_id: str) -> dict[str, str]:
        """Tên HIỂN THỊ của thành viên (member_id → tên) từ snapshot đã đồng bộ (cache V3) — chỉ để thay UUID trên
        thẻ cảnh báo. Không cấp quyền, không đọc Plane live; chưa có snapshot / lỗi → {} (UI hiển thị ID)."""
        gateway = getattr(self.v3, 'gateway', None)
        store = getattr(self.v3, 'sync_store', None)
        if gateway is None or store is None or not store.snapshot_info(self.v3.workspace, project_id):
            return {}
        try:
            page = PlaneReadSnapshotBridge(gateway, project_id, timeout_s=2.0).list_members()
        except Exception:  # noqa: BLE001 — tên chỉ để hiển thị
            return {}
        return {m.member_id: m.preferred_name for m in page.items}

    def _alert_job(self, alert: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        """WI-03.3 (chỉ đọc, SQLite cục bộ): job phân tích của ĐÚNG fingerprint hiện tại — để UI biết đang chạy / lịch
        chạy lại / mã lỗi an toàn. Không gọi Plane/LLM. Lease hết hạn → không coi là đang chạy."""
        jobs = [j for j in self.v3.alerts.jobs(alert['alert_id']) if j['fingerprint'] == alert['fingerprint']]
        if not jobs:
            return None
        j = jobs[-1]
        if (not j.get('manual') and (not self.v3.alerts.auto_analyze or self.v3.alerts.auto_budget_reached(now))
                and j['state'] in ('QUEUED', 'RETRY_WAIT')):
            return None            # job tự động tồn đọng đang tạm dừng (tắt tự động): UI mời người dùng tự yêu cầu
        lease = datetime.fromisoformat(j['lease_until']) if j.get('lease_until') else None
        return {'state': j['state'], 'running': j['state'] == 'RUNNING' and lease is not None and lease > now,
                'next_attempt_at': datetime.fromisoformat(j['next_attempt_at']) if j.get('next_attempt_at') else None,
                'attempts': j.get('attempts'), 'safe_error_code': j.get('safe_error_code')}

    def _scoped_alert(self, member_token: str | None, alert_id: str) -> tuple[Any, dict[str, Any]]:
        self._member(member_token)
        if not self.alerts_enabled:
            raise BackendError(ErrorCode.FORBIDDEN, 'Tính năng cảnh báo chưa bật.')
        alert = self.v3.alerts.get_group(alert_id)          # nhóm cảnh báo (id nhóm hoặc id một rủi ro trong nhóm)
        if alert is None or alert['workspace'] != self.v3.workspace or alert['status'] != 'OPEN':
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy cảnh báo trong phạm vi của bạn.')
        verified = self._verify_project(member_token, alert['project_id'])
        return verified, alert

    def mark_alert(self, member_token: str | None, alert_id: str, *, dismiss: bool = False) -> None:
        (rec, _, _, _), alert = self._scoped_alert(member_token, alert_id)
        self.v3.alerts.mark(alert['alert_id'], rec.member_id, datetime.now(timezone.utc), dismiss=dismiss)

    def hide_alert(self, member_token: str | None, alert_id: str, *, hidden: bool) -> None:
        """Ẩn / bỏ ẩn nhóm cảnh báo CHO RIÊNG member (quyền kiểm live). Không đóng rủi ro, không ảnh hưởng người khác;
        nhóm tự hiện lại khi có rủi ro mới hoặc nghiêm trọng hơn (AlertStore.set_hidden)."""
        (rec, _, _, _), alert = self._scoped_alert(member_token, alert_id)
        self.v3.alerts.set_hidden(alert['alert_id'], rec.member_id, datetime.now(timezone.utc), hidden=hidden)

    def reanalyze_alert(self, member_token: str | None, alert_id: str) -> dict[str, Any]:
        """Yêu cầu Agent nền phân tích lại MỘT cảnh báo (quyền kiểm tra live). Có kiểm soát ở AlertStore: một cảnh báo,
        khoảng tối thiểu giữa hai lần, giới hạn hàng chờ — không gọi LLM ngay trong request UI."""
        _, alert = self._scoped_alert(member_token, alert_id)
        ok, code, at = self.v3.alerts.request_reanalysis(alert['alert_id'], datetime.now(timezone.utc))
        return {'queued': ok, 'code': code, 'next_allowed_at': at}

    def act_on_alert(self, member_token: str | None, alert_id: str, option_index: int | None = None,
                     member_id: str | None = None) -> dict[str, Any]:
        """Lập đề xuất từ khuyến nghị ĐÃ KIỂM CHỨNG của cảnh báo, không bắt người dùng chat lại.

        - Khuyến nghị có thay đổi cụ thể (ACTION_PLAN.options[i].proposal do Agent tự chọn, hoặc gợi ý F03 đã kiểm chứng)
          → backend đọc LẠI Plane live ngay lúc bấm (quyền, Work Item, roster), dựng ProposedAction ASSIGN /
          UPDATE_WORK_ITEM với before_state_fingerprint hiện tại rồi đưa vào CÙNG F07 → F06 → F08 của graph
          (AgentRunner.start_seeded_proposal). Không gọi lại AI.
        - Không có thay đổi cụ thể → hội thoại mới: Agent đọc lại dữ liệu và tự quyết lập đề xuất.
        → {'token', 'outcome': 'REVIEW' | 'CHAT' | 'BLOCKED', 'message'}."""
        started = time.monotonic()
        alerts = getattr(self.v3, 'alerts', None)
        key = (alerts.group_id_of(alert_id) if alerts is not None else None) or alert_id   # khóa theo NHÓM cảnh báo
        with self._lock:
            lock = self._alert_action_locks.setdefault(key, threading.Lock())
        try:
            with lock:
                return self._act_on_alert(member_token, alert_id, option_index, member_id)
        finally:
            import logging
            logging.getLogger(__name__).info('act_on_alert duration_ms=%d', round((time.monotonic() - started) * 1000))

    def _act_on_alert(self, member_token, alert_id, option_index, member_id):
        (rec, entry, member, snap), alert = self._scoped_alert(member_token, alert_id)
        analysis = alert.get('analysis') if isinstance(alert.get('analysis'), dict) else {}
        claim = analysis.get('claim') if alert.get('analysis_status') == 'READY' else None
        if not isinstance(claim, dict) or claim.get('conclusion') in (None, 'INSUFFICIENT_EVIDENCE'):
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               'Cảnh báo chưa có khuyến nghị đã kiểm chứng. Hãy phân tích lại hoặc mở hội thoại xử lý.')
        candidates = {c.get('member_id') for c in claim.get('candidates') or []}
        if member_id is not None and member_id not in candidates \
                and member_id not in {m for o in claim.get('options') or [] for m in o.get('member_ids') or []}:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Ứng viên không thuộc gợi ý F03 đã kiểm chứng của cảnh báo.')
        change = _verified_change(claim, option_index, member_id)
        token = self._project_session(rec, alert['project_id'], entry, member)
        from proactive.service import alert_action_request
        prompt = None if change else alert_action_request(alert, claim, option_index, member_id)
        alert_id = alert['alert_id']                       # id nhóm: mọi đường vào cùng nhóm chống trùng đề xuất
        source = f"alert:{alert_id}"
        self._refresh_review_store()
        for _, prior in self._project_threads(alert['project_id']):
            if not prior.review_request_id:
                continue
            if not ((change and prior.seeded_source_ref == source) or (prompt and prior.user_request == prompt)):
                continue
            pending = self._effective_review(prior, datetime.now(timezone.utc))
            if pending is None or pending.status != 'PENDING':
                continue
            current, _, _ = self._review_documents(prior.review_request_id)
            decisions = self.runtime.review.approvals(prior.review_request_id)
            for draft in prior.draft_actions:
                action = current.get(draft.action_id, draft)
                if action.action_id not in pending.action_ids or any(
                        d.action_id == action.action_id and d.revision == action.revision
                        and d.reviewed_payload_hash == action.payload_hash and d.invalidated_at is None
                        and d.decision.value in ('APPROVE', 'REJECT') for d in decisions):
                    continue
                if change and not _matches_alert_change(action, change):
                    continue
                return {'token': token, 'outcome': 'REVIEW', 'message': 'Phương án này đã có đề xuất chờ duyệt.'}
        # N1: chỉ đánh dấu "đã đọc" SAU KHI thao tác thành công (lỗi/BLOCKED → cảnh báo vẫn chưa đọc).
        if change is None:
            self.create_conversation(token)
            self.send_chat(token, prompt)
            _, _, ui = self._ctx(token)
            st = self._state(ui.current_thread) if ui.current_thread else None
            outcome = 'REVIEW' if st is not None and st.wait_state == WaitState.PENDING_REVIEW else 'CHAT'
            self.v3.alerts.mark(alert_id, rec.member_id, datetime.now(timezone.utc), dismiss=False)
            return {'token': token, 'outcome': outcome, 'message': None}
        action = self._action_from_verified_change(token, alert, claim, change, snap)
        state = self._start_seeded(token, alert, action)
        if state.wait_state == WaitState.PENDING_REVIEW:
            self.v3.alerts.mark(alert_id, rec.member_id, datetime.now(timezone.utc), dismiss=False)
            return {'token': token, 'outcome': 'REVIEW', 'message': None}
        err = state.errors[-1].safe_message if state.errors else 'Không lập được đề xuất.'
        return {'token': token, 'outcome': 'BLOCKED', 'message': err}

    def _action_from_verified_change(self, token: str | None, alert: dict[str, Any], claim: dict[str, Any],
                                     change: dict[str, Any], snap: PlaneReadSnapshotBridge):
        """Đọc LẠI Plane live (không cache) và dựng ProposedAction; dữ liệu đã đổi khác khuyến nghị → từ chối rõ ràng."""
        from shared.hashing import compute_payload_hash
        from shared.models import (ActionStatus, AssignmentResolution, AssignPayload, EvidenceRef, Operation, Priority,
                                   ProposedAction, SourceFeature, UpdateWorkItemPayload)
        from validator.fingerprint import compute_work_item_fingerprint
        actor, _, _ = self._ctx(token)
        wid = change['work_item_id']
        found = snap.get_work_item(wid)
        if found.status != 'FOUND' or found.item is None:
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE if found.status == 'UNKNOWN' else ErrorCode.NOT_FOUND,
                               'Không đọc được Work Item hiện tại trên Plane; chưa lập đề xuất.')
        item = found.item
        if (item.state_group or '').lower() in ('completed', 'cancelled'):
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Công việc đã đóng trên Plane; khuyến nghị không còn áp dụng.')
        now = datetime.now(timezone.utc)
        if change['operation'] == 'ASSIGN':
            member = change['assignee_id']
            roster = {m.member_id: m for m in snap.list_members().items}
            m = roster.get(member)
            if m is None or m.status != 'active' or not m.eligible:
                raise BackendError(ErrorCode.VALIDATION_FAILED, 'Ứng viên không còn là thành viên đủ điều kiện của dự án.')
            if member in item.assignee_ids:
                raise BackendError(ErrorCode.VALIDATION_FAILED, 'Ứng viên đã là người phụ trách công việc này.')
            payload = AssignPayload(work_item_id=wid, assignee_ids=[member])
            op, resolution, rid = Operation.ASSIGN, AssignmentResolution.RECOMMENDED, claim.get('recommendation_id')
        else:
            fields = {k: change[k] for k in ('due_date', 'priority') if k in change}
            if 'due_date' in fields:
                from datetime import date as _date
                fields['due_date'] = _date.fromisoformat(fields['due_date'])
                if fields['due_date'] < now.astimezone(BUSINESS_TIMEZONE).date():
                    raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hạn mới đã ở quá khứ; hãy phân tích lại cảnh báo.')
            if 'priority' in fields:
                fields['priority'] = Priority(fields['priority'])
            payload = UpdateWorkItemPayload(work_item_id=wid, **fields)
            op, resolution, rid = Operation.UPDATE_WORK_ITEM, AssignmentResolution.UNASSIGNED, None
        action_id = str(uuid.uuid4())
        evidence = [EvidenceRef(kind='PLANE_WORK_ITEM', source_id=wid, project_id=actor.project_id,
                                provenance='Plane READ (đọc lại lúc lập đề xuất từ cảnh báo)', captured_at=now)]
        return ProposedAction(
            action_id=action_id, project_id=actor.project_id, source_feature=SourceFeature.PROACTIVE, operation=op,
            payload=payload, evidence_refs=evidence, read_complete=True, assignment_resolution=resolution,
            recommendation_id=rid if isinstance(rid, str) and _uuid_like(rid) else None,
            based_on_snapshot_at=now, before_state_fingerprint=compute_work_item_fingerprint(item), revision=1,
            payload_hash=compute_payload_hash(action_id=action_id, project_id=actor.project_id, operation=op, revision=1,
                                              payload=payload),
            status=ActionStatus.DRAFT, created_at=now)

    def _start_seeded(self, token: str | None, alert: dict[str, Any], action) -> AgentGraphState:
        """Thread mới của phiên dự án (như send_chat) → graph seed_proposal → F07 → F06. Ghi vào hội thoại hiện hành."""
        actor, rec, ui = self._ctx(token)
        self._ensure_conversation(actor, ui)
        title = {'ASSIGN': 'Đề xuất phân công', 'UPDATE_WORK_ITEM': 'Đề xuất cập nhật công việc'}.get(
            action.operation.value, 'Đề xuất')
        text = f"{title} từ cảnh báo {', '.join(alert.get('rules') or [alert['rule']])}: {alert.get('title')}"
        self._begin_turn(ui, text)
        try:
            thread_id = f'ui-{uuid.uuid4().hex}'
            with self._lock:
                self._threads[thread_id] = _Thread(thread_id, actor.project_id, actor.actor_id, rec.session_id,
                                                   datetime.now(timezone.utc))
            ui.current_thread = thread_id
            state = self.runtime.runner.start_seeded_proposal(
                thread_id=thread_id, session_user_id=actor.actor_id, project_id=actor.project_id,
                session_member_id=actor.plane_member_id, user_request=text, actions=[action],
                source_ref=f"alert:{alert['alert_id']}")
            with self._lock:
                ui.chat.append({'role': 'ASSISTANT', 'content': describe_state(state)})
            return state
        finally:
            with self._lock:
                ui.processing_chat = False
            self._persist_conversation(ui)

    def handoff_alert(self, member_token: str | None, alert_id: str) -> str:
        """"Xử lý" (§7): kiểm tra quyền live → phiên project → hội thoại MỚI có alert_id/fingerprint/evidence đã lọc scope
        → Agent đọc lại dữ liệu hiện tại. Không tạo approval từ nền; mọi đề xuất vẫn qua F07 → F06."""
        (rec, entry, member, _), alert = self._scoped_alert(member_token, alert_id)
        token = self._project_session(rec, alert['project_id'], entry, member)
        self.create_conversation(token)
        refs = ', '.join(dict.fromkeys(ref for r in alert.get('risks') or [{'evidence': alert.get('evidence')}]
                                       for ref in ((r.get('evidence') or {}).get('refs') or [])[:10]))
        stale = ' Phân tích nền đã lỗi thời so với dữ liệu mới — hãy đối chiếu lại.' if alert['analysis_status'] == 'STALE' else ''
        rules = ', '.join(alert.get('rules') or [alert['rule']])
        text = (f"Xử lý cảnh báo {rules}: {alert['title']} (đối tượng {alert['subject_id']}, "
                f"alert {alert['alert_id'][:12]}, fingerprint "
                f"{alert['fingerprint'][:12]}, bằng chứng: {refs}).{stale} Hãy đọc lại dữ liệu hiện tại, cho biết cảnh "
                'báo còn đúng không và đề xuất hướng xử lý.')
        if 'P01' in (alert.get('rules') or [alert['rule']]):
            text += ' Đối chiếu chi tiết hiện tại của đúng Work Item này, gồm due_date và state_group.'
        self.send_chat(token, text)
        self.v3.alerts.mark(alert['alert_id'], rec.member_id, datetime.now(timezone.utc), dismiss=False)   # N1
        return token
    def _workspace_dashboard_view(
        self,
        actor: ActorContext,
        snap: PlaneReadSnapshotBridge,
        *, roster: PlaneReadSnapshotBridge | None = None,
    ) -> WorkItemsView:
        """Đọc tối thiểu dữ liệu cần cho Dashboard tổng hợp."""
        members = (roster or snap).list_members()
        items = snap.search_work_items()

        return WorkItemsView(
            actor=actor,
            items=list(items.items),
            states=[],
            done_state_ids=frozenset(),
            done_states_known=False,
            members={
                m.member_id: m.preferred_name
                for m in members.items
            },
            assignable_members=[
                (m.member_id, m.preferred_name)
                for m in members.items
                if m.status == 'active' and m.eligible
            ],
            cycles=[],
            labels={},
            read_complete=items.complete and members.complete,
            provenance=(
                items.provenance
                or self.wiring_info()['plane_read']
            ),
            fetched_at=items.fetched_at,
        )
    def _work_items_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge, *,
                         roster: PlaneReadSnapshotBridge | None = None) -> WorkItemsView:
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='dashboard-read') as pool:
            reads = [pool.submit(read) for read in (snap.search_work_items, (roster or snap).list_members, snap.list_cycles,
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
    if rec_id is not None and action.source_feature in (SourceFeature.F01, SourceFeature.F02):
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
        titles = '; '.join(f'"{getattr(a.payload, "title", None) or getattr(a.payload, "work_item_id", None) or a.action_id}"' for a in pending)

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

    def managers(self) -> list[AgentActor]:
        """Phạm vi MVP: chỉ mục danh bạ có vai trò được đăng nhập (OWNER nội bộ = Project Admin của dự án đó).
        Mục MEMBER / AUTHORIZED_ROLE vẫn nằm trong project_ids() (dữ liệu cho phân tích) nhưng không cấp quyền."""
        return [a for a in self.actors() if a.taskmate_role in LOGIN_ROLES]

    def projects_of_member(self, member_id: str) -> frozenset[str]:
        """actor_projects cho Plane list_projects: actor_scope = plane_member_id (chỉ dự án được quản lý)."""
        return frozenset(a.project_id for a in self.managers() if a.plane_member_id == member_id)

    def entry(self, member_id: str, project_id: str, member: Any = None) -> AgentActor | None:
        return next((a for a in self.managers() if a.plane_member_id == member_id and a.project_id == project_id),
                    None)

    def candidate_projects(self, member_id: str) -> frozenset[str]:
        """Project có thể mở cho member (trước khi kiểm tra roster Plane)."""
        return self.projects_of_member(member_id)

    def login_members(self, rosters: dict[str, Any]) -> dict[str, str]:
        """Danh tính đăng nhập sandbox: member_id → tên dự phòng (allowlist = danh bạ)."""
        out: dict[str, str] = {}
        for a in self.managers():
            out.setdefault(a.plane_member_id, a.display_name)
        return out

    def taskmate_role(self, *, session_user_id: str, project_id: str) -> ApproverRole | None:
        return next((a.taskmate_role for a in self.managers()
                     if a.actor_id == session_user_id and a.project_id == project_id), None)


# ---------------------------------------------------------------- phạm vi MVP (một nơi duy nhất quyết định)
# Người được ĐĂNG NHẬP / quản lý dự án trong TaskMate AI (cả hai dùng chung giao diện, Agent, F07→F06→F07→F08):
#   - Workspace Owner: role_slug WORKSPACE trên Plane = 'owner' (MCP get_workspace_members, xác minh Live) → quản lý
#     MỌI dự án của workspace mà Plane thực sự cho họ quyền ghi: có trong roster dự án đầy đủ với project role
#     admin hoặc contributor (F07/F08 vẫn yêu cầu approver là thành viên dự án có quyền ghi — không đổi).
#   - Project Admin: project role Plane = 'admin' → chỉ các dự án đó.
# Member/Guest (contributor không phải Workspace Owner, guest/commenter/viewer) và mọi giá trị lạ/không đọc được →
# KHÔNG có vai trò TaskMate (không đăng nhập, không mở dự án, không duyệt; fail closed). Dữ liệu của họ (roster,
# Work Item, kỹ năng) KHÔNG bị lọc: F03/RAG/Proactive vẫn đọc đầy đủ để phân tích và đề xuất nhân sự.
# Cả hai vai trò ánh xạ vào ApproverRole.OWNER NỘI BỘ (mức phê duyệt F07 hiện có) — "OWNER" nội bộ KHÔNG phải nhãn
# "Workspace Owner"; nhãn hiển thị lấy từ SCOPE_* bên dưới.
SCOPE_WORKSPACE_OWNER = 'WORKSPACE_OWNER'
SCOPE_PROJECT_ADMIN = 'PROJECT_ADMIN'
SCOPE_LABEL = {SCOPE_WORKSPACE_OWNER: 'Workspace Owner', SCOPE_PROJECT_ADMIN: 'Project Admin'}
WORKSPACE_OWNER_SLUG = 'owner'
LOGIN_ROLES = frozenset({ApproverRole.OWNER})
LOGIN_SCOPE_MESSAGE = ('Không tìm thấy thành viên trong danh tính được phép. TaskMate AI chỉ dành cho Workspace Owner '
                       'và Project Admin trên Plane.')
"""Vai trò TaskMate nội bộ được đăng nhập (danh bạ phiên): chỉ OWNER. MEMBER / AUTHORIZED_ROLE / lạ → không."""

# Vai trò dự án Plane (REST v2 `role`, đã xác minh Live 2026-11-26: chỉ thấy 'admin' ↔ v1 20, 'contributor' ↔ v1 15).
# Chỉ project admin tự nó cho vai trò TaskMate; contributor chỉ đủ khi người đó là Workspace Owner.
PLANE_PROJECT_ROLE_TO_TASKMATE: dict[str, ApproverRole] = {
    'project:admin': ApproverRole.OWNER,
}
_WORKSPACE_OWNER_PROJECT_ROLES = frozenset({'project:admin', 'project:contributor'})
PLANE_ACTOR_PREFIX = 'plane:'


def _display_role(roles: set[ApproverRole] | None) -> ApproverRole | None:
    """Vai trò cao nhất để HIỂN THỊ (OWNER > AUTHORIZED_ROLE > MEMBER); không dùng cho kiểm tra quyền."""
    for role in (ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE, ApproverRole.MEMBER):
        if roles and role in roles:
            return role
    return None


def _display_scope(scopes: set[str] | None) -> str | None:
    """Nhãn phạm vi cao nhất để HIỂN THỊ (Workspace Owner > Project Admin); không dùng cho kiểm tra quyền."""
    for scope in (SCOPE_WORKSPACE_OWNER, SCOPE_PROJECT_ADMIN):
        if scopes and scope in scopes:
            return scope
    return None


def scope_label(scope: str | None, role: ApproverRole | None = None) -> str:
    """Nhãn hiển thị: 'Workspace Owner' / 'Project Admin'; thiếu phạm vi → tên vai trò nội bộ (không gọi là Owner)."""
    if scope in SCOPE_LABEL:
        return SCOPE_LABEL[scope]
    return 'Project Admin' if role == ApproverRole.OWNER else (role.value if role is not None else '—')


def plane_actor_id(member_id: str) -> str:
    """actor_id sandbox của member trong workspace mode (cùng giá trị ở mọi project; vai trò tra theo project)."""
    return f'{PLANE_ACTOR_PREFIX}{member_id}'


def management_scope(member: Any, *, workspace_owner: bool = False) -> str | None:
    """Phạm vi quản lý của MỘT dòng roster dự án đã đọc ĐỦ (member active, không phải bot, role dự án đã xác minh):
    SCOPE_WORKSPACE_OWNER | SCOPE_PROJECT_ADMIN | None (Member/Guest/không rõ — fail closed).
    workspace_owner: bằng chứng role_slug workspace = 'owner' đọc từ Plane trong CÙNG lần kiểm tra."""
    if member is None or getattr(member, 'status', None) != 'active' or getattr(member, 'eligible', False) is not True:
        return None
    role = getattr(member, 'role', None)
    if workspace_owner is True and role in _WORKSPACE_OWNER_PROJECT_ROLES:
        return SCOPE_WORKSPACE_OWNER
    if role in PLANE_PROJECT_ROLE_TO_TASKMATE:
        return SCOPE_PROJECT_ADMIN
    return None


def taskmate_role_from_plane(member: Any, *, workspace_owner: bool = False) -> ApproverRole | None:
    """Vai trò TaskMate của MỘT dòng roster dự án đã đọc ĐỦ theo phạm vi MVP (management_scope). Workspace Owner và
    Project Admin → ApproverRole.OWNER nội bộ; mọi trường hợp khác → None."""
    return ApproverRole.OWNER if management_scope(member, workspace_owner=workspace_owner) in SCOPE_LABEL else None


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
    STALE_GRACE_S = 300.0
    """Discovery lỗi TẠM THỜI (timeout/429/reset) trong khoảng này kể từ lần đọc ĐỦ gần nhất → giữ phạm vi đó thay vì
    xóa về rỗng. An toàn: phạm vi chỉ nói project TỒN TẠI; quyền luôn xác minh lại bằng roster Plane mới ở mỗi lần
    truy cập (project bị xóa / member bị loại → roster lỗi/không có → vẫn chặn). Quá hạn → rỗng (fail closed)."""

    def __init__(self, discovery, plane: Any = None, *, clock=None):
        import time as _time
        self._discovery = discovery
        self._plane = plane
        self._clock = clock or _time.monotonic
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()   # single-flight: chỉ một thread gọi discovery (mạng) một lúc
        self._scope: dict[str, str] = {}
        self._scope_until = float('-inf')
        self._good_at: float | None = None
        self._discovery_complete = False
        self.error: str | None = None
        self.failure: ReadFailure | None = None

    def bind(self, plane: Any) -> None:
        self._plane = plane

    def refresh(self) -> None:
        """Buộc đọc lại discovery ở lần hỏi kế tiếp (nút "Làm mới danh sách")."""
        with self._lock:
            self._scope_until = float('-inf')

    def _within_grace(self, now: float) -> bool:
        return self._good_at is not None and now - self._good_at < self.STALE_GRACE_S

    def _cache_usable(self, now: float) -> bool:
        """Phạm vi trong cache chỉ dùng được khi chưa hết hạn VÀ (chưa từng đọc đủ, tức phạm vi rỗng/lỗi, hoặc lần đọc
        đủ gần nhất còn trong ân hạn). Không gọi refresh() ở mỗi lần dựng trang (nhanh), nhưng không bao giờ phục vụ
        phạm vi đã quá STALE_GRACE_S kể từ lần đọc đủ — quá hạn → đọc lại, lỗi → rỗng (fail closed)."""
        # Phạm vi rỗng (fail closed) luôn an toàn để phục vụ tới hết RETRY_S; chỉ phạm vi CÓ dự án mới cần còn ân hạn.
        return now < self._scope_until and (not self._scope or self._good_at is None or self._within_grace(now))

    def _projects(self) -> dict[str, str]:
        with self._lock:
            now = self._clock()
            if self._cache_usable(now):
                return dict(self._scope)
            serve_stale = self._within_grace(now)
        # Discovery (mạng, có thể vài giây) chạy NGOÀI self._lock: thread khác không bị chặn. Đã có phạm vi còn trong
        # ân hạn → không chờ thread đang làm mới, trả phạm vi đó; chưa có → chờ (lần đầu phải có dữ liệu đủ).
        if not self._refresh_lock.acquire(blocking=not serve_stale):
            with self._lock:
                return dict(self._scope)
        try:
            with self._lock:
                if self._cache_usable(self._clock()):      # thread khác vừa làm mới xong
                    return dict(self._scope)
            failure = None
            try:
                fetch = getattr(self._discovery, 'fetch', None)
                found, failure = fetch() if callable(fetch) else (self._discovery(), None)
            except Exception:
                found = None
            with self._lock:
                now = self._clock()
                self.failure = failure if found is None else None
                self._discovery_complete = found is not None
                if found is not None:
                    self._scope = {p.project_id: p.name for p in found}
                    self._scope_until = now + self.SCOPE_TTL_S
                    self._good_at = now
                    self.error = None
                elif self._within_grace(now):
                    self._scope_until = now + self.RETRY_S   # giữ phạm vi đủ gần nhất, thử lại sau RETRY_S
                else:
                    self._scope = {}
                    self._scope_until = now + self.RETRY_S
                    self.error = ('Chưa đọc được đầy đủ danh sách dự án từ Plane; tạm thời không mở được dự án nào. '
                                  + login_failure_message(failure, what='danh sách dự án'))
                    if failure is not None and failure.retry_after_s:
                        # Retry-After của discovery: không gọi lại trước thời điểm server cho phép
                        self._scope_until = now + max(self.RETRY_S, failure.retry_after_s)
                return dict(self._scope)
        finally:
            self._refresh_lock.release()
    def project_ids(self) -> frozenset[str]:
        return frozenset(self._projects())

    def project_names(self) -> dict[str, str]:
        return self._projects()

    def discovered_names(self) -> tuple[dict[str, str], bool]:
        names = self._projects()
        with self._lock:
            return names, self._discovery_complete and names == self._scope

    def projects_of_member(self, member_id: str) -> frozenset[str]:
        """actor_projects cho adapter list_projects: chỉ là phạm vi hiển thị; quyền luôn kiểm tra qua roster."""
        return self.project_ids()

    def candidate_projects(self, member_id: str) -> frozenset[str]:
        return self.project_ids()

    OWNER_READ_TIMEOUT_S = 10.0

    def workspace_owners(self) -> frozenset[str]:
        """member_id có role_slug WORKSPACE = 'owner' theo Plane, đọc MỚI mỗi lần hỏi (adapter live dùng chung hồ sơ
        workspace tối đa PROFILE_SHARE_S). Không đọc được / adapter không hỗ trợ → rỗng: không ai được coi là Workspace
        Owner (Project Admin vẫn theo project role) — fail closed, thu hồi có hiệu lực ở lần kiểm tra kế tiếp."""
        return self.workspace_owner_evidence(None)[0]

    def workspace_owner_evidence(self, member_ids: set[str] | None) -> tuple[frozenset[str], bool]:
        if member_ids == set():
            return frozenset(), True
        scoped = getattr(self._plane, 'workspace_member_roles_for', None)
        try:
            if member_ids is not None and callable(scoped):
                res = scoped(member_ids=member_ids, timeout_s=self.OWNER_READ_TIMEOUT_S)
            else:
                res = self._plane.workspace_member_roles(timeout_s=self.OWNER_READ_TIMEOUT_S)
        except Exception:
            return frozenset(), False
        data = getattr(res, 'data', None)
        if getattr(res, 'status', None) not in ('SUCCESS', 'INCOMPLETE') or not isinstance(data, dict):
            return frozenset(), False
        covered = (res.status == 'SUCCESS' and res.read_complete if member_ids is None
                   else all(isinstance(data.get(mid), str) and data[mid] for mid in member_ids))
        return frozenset(m for m, r in data.items() if r == WORKSPACE_OWNER_SLUG), covered

    def scope_of(self, member: Any, *, owners: frozenset[str] | None = None) -> str | None:
        """Phạm vi quản lý của dòng roster (management_scope). owners=None → đọc workspace_owners() khi cần."""
        if management_scope(member, workspace_owner=True) is None:
            return None                                    # không thể có vai trò: không đọc thêm
        if owners is None:
            owners, _ = self.workspace_owner_evidence({member.member_id})
        return management_scope(member, workspace_owner=getattr(member, 'member_id', None) in owners)

    def role_of(self, member: Any, *, owners: frozenset[str] | None = None) -> ApproverRole | None:
        """Vai trò TaskMate (kiểm quyền F07/F08/backend). Project Admin không cần đọc vai trò workspace."""
        if taskmate_role_from_plane(member) is not None:
            return ApproverRole.OWNER
        return ApproverRole.OWNER if self.scope_of(member, owners=owners) in SCOPE_LABEL else None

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
        scope = self.scope_of(member)
        if scope not in SCOPE_LABEL:
            return None
        return AgentActor(plane_actor_id(member_id), member.full_name or member.preferred_name, project_id, member_id,
                          ApproverRole.OWNER, scope)

    def login_members(self, rosters: dict[str, Any], *, owners: frozenset[str] | None = None) -> dict[str, str]:
        owners = self.workspace_owners() if owners is None else owners
        out: dict[str, str] = {}
        for roster in rosters.values():
            for mid, m in (roster or {}).items():
                if self.scope_of(m, owners=owners) is not None:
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

        return self.role_of(roster.get(member_id)) if roster is not None else None
def _uuid_like(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _matches_alert_change(action, change) -> bool:
    if action.operation.value != change.get('operation'):
        return False

    payload = action.payload.model_dump(
        mode='json',
        exclude_none=True
    )

    expected = {
        k: v for k, v in change.items()
        if k != 'operation'
    }

    if 'assignee_id' in expected:
        expected['assignee_ids'] = [
            expected.pop('assignee_id')
        ]

    return all(
        payload.get(k) == v
        for k, v in expected.items()
    )

def _verified_change(claim: dict[str, Any], option_index: int | None, member_id: str | None) -> dict[str, Any] | None:
    """Thay đổi cụ thể ĐÃ KIỂM CHỨNG (grounding) của khuyến nghị: proposal của phương án được chọn (ACTION_PLAN) hoặc
    ASSIGN theo gợi ý F03 (STAFFING_RECOMMENDATION). Không có → None (đi đường hội thoại)."""
    if claim.get('conclusion') == 'ACTION_PLAN':
        options = claim.get('options') or []
        i = claim.get('recommended_option') if option_index is None else option_index
        if not isinstance(i, int) or not 0 <= i < len(options):
            return None
        change = options[i].get('proposal')
        if change and change.get('operation') == 'ASSIGN' and member_id:
            if member_id not in (options[i].get('member_ids') or []):
                raise BackendError(ErrorCode.VALIDATION_FAILED, 'Ứng viên không thuộc phương án đã kiểm chứng.')
            change = {**change, 'assignee_id': member_id}
        return change
    if claim.get('conclusion') == 'STAFFING_RECOMMENDATION' and claim.get('work_item_id') and claim.get('candidates'):
        ranked = sorted(claim['candidates'], key=lambda c: c.get('rank') or 99)
        return {'operation': 'ASSIGN', 'work_item_id': claim['work_item_id'],
                'assignee_id': member_id or ranked[0]['member_id']}
    return None


DIAGNOSTIC_LOGGERS = ('plane', 'runtime', 'agent', 'proactive', 'sync', 'ui', 'f03')
_DIAG_HANDLERS: dict[str, Any] = {}
"""Logger của TaskMate ghi vào file chẩn đoán (chỉ mã lỗi/loại/thời gian — các log này không chứa token/nội dung).
Không gắn vào root: tránh log URL của thư viện HTTP bên thứ ba."""


def configure_diagnostic_log(data_dir: Path) -> Path | None:
    """<data_dir>/logs/taskmate-diagnostics.log (xoay vòng 5 MB × 5): lỗi đọc Plane, login telemetry, answer_limitations,
    phân loại LLM_UNAVAILABLE… còn lại sau khi console launcher đóng. Gọi lại nhiều lần không gắn trùng handler.
    TASKMATE_DIAGNOSTIC_LOG=0 → tắt."""
    import logging
    from logging.handlers import RotatingFileHandler
    if (os.getenv('TASKMATE_DIAGNOSTIC_LOG') or '1').strip().lower() in ('0', 'false', 'no', 'off'):
        return None
    path = (Path(data_dir) / 'logs' / 'taskmate-diagnostics.log').resolve()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    handler = _DIAG_HANDLERS.get(str(path))
    if handler is None:                       # MỘT handler cho mọi logger (nhiều handler xoay cùng file là không an toàn)
        handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding='utf-8', delay=True)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s'))
        _DIAG_HANDLERS[str(path)] = handler
    stale = [h for key, h in _DIAG_HANDLERS.items() if key != str(path)]
    for name in DIAGNOSTIC_LOGGERS:
        log = logging.getLogger(name)
        for old in stale:                     # một process chỉ ghi MỘT file chẩn đoán (thư mục dữ liệu hiện hành)
            if old in log.handlers:
                log.removeHandler(old)
        if handler not in log.handlers:
            log.addHandler(handler)
        if log.level == logging.NOTSET or log.level > logging.INFO:
            log.setLevel(logging.INFO)
    for key in [k for k in _DIAG_HANDLERS if k != str(path)]:
        _DIAG_HANDLERS.pop(key).close()
    return path


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        dt = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _read_only_rows(path: str, sql: str, args: tuple) -> list[tuple]:
    """Đọc SQLite ở chế độ CHỈ ĐỌC (mode=ro) — không đụng kết nối/khóa ghi của Sync / kho cảnh báo. Lỗi → []."""
    import sqlite3
    if not path or path == ':memory:':
        return []
    try:
        conn = sqlite3.connect(f'file:{Path(path).resolve().as_posix()}?mode=ro', uri=True, timeout=2)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


# ------------------------------------------------------------------ login stability: ngân sách chung + nguyên nhân lỗi

LOGIN_BUDGET_S = float(os.getenv('TASKMATE_LOGIN_BUDGET_S') or 20.0)
"""Ngân sách thời gian CHUNG cho một lần đăng nhập (mọi lần đọc roster dùng phần còn lại; mỗi lần vẫn ≤ timeout đọc
mặc định 10s) — không tăng timeout, chỉ chặn tổng thời gian khi nhiều dự án chậm."""
LOGIN_HINT_TTL_S = 600.0
"""Gợi ý thứ tự (dự án đã thấy thành viên trong danh sách hiển thị). Chỉ quyết định ĐỌC dự án nào trước — quyền luôn
xác minh bằng roster đọc mới tại lúc đăng nhập."""
FIRST_OVERVIEW_ROSTER_TIMEOUT_S = 20.0
LOGIN_HANDOFF_TTL_S = 30.0
"""Roster đầy đủ đọc trong lần đăng nhập được Dashboard tổng hợp ĐẦU TIÊN của đúng phiên đó dùng lại (một lần, trong
TTL này) — tránh đọc lại cùng roster vài giây sau. Hết hạn → overview đọc lại như thường."""
_FAILURE_RANK = {ErrorCode.AUTH_FAILED: 0, ErrorCode.FORBIDDEN: 1, ErrorCode.RATE_LIMITED: 2, ErrorCode.TIMEOUT: 3,
                 ErrorCode.UPSTREAM_ERROR: 4}


def _worst_failure(failures: list[ReadFailure]) -> ReadFailure | None:
    """Nguyên nhân nên báo người dùng: lỗi quyền token > 429 > timeout > lỗi upstream > dữ liệu thiếu."""
    return min(failures, key=lambda f: _FAILURE_RANK.get(f.code, 9), default=None)


def login_failure_message(failure: ReadFailure | None, *, what: str = 'danh sách thành viên dự án') -> str:
    """Thông điệp AN TOÀN theo nguyên nhân (không body/token) — người dùng biết vì sao và có nên thử lại ngay không."""
    if failure is None:
        return f'Chưa đọc đủ {what} từ Plane. Vui lòng thử lại.'
    code = failure.code
    if code == ErrorCode.RATE_LIMITED:
        wait = f'sau khoảng {int(failure.retry_after_s + 0.999)} giây' if failure.retry_after_s else 'sau ít giây'
        return f'Plane đang giới hạn tần suất truy cập (429) khi đọc {what}. Vui lòng thử lại {wait}.'
    if code == ErrorCode.AUTH_FAILED:
        return f'Plane từ chối token READ (401) khi đọc {what}. Kiểm tra PLANE_API_TOKEN; thử lại không giúp được.'
    if code == ErrorCode.FORBIDDEN:
        return f'Token READ không có quyền đọc {what} (403). Kiểm tra quyền của token trên Plane.'
    if code == ErrorCode.TIMEOUT:
        return f'Plane phản hồi quá chậm khi đọc {what} (hết thời gian chờ). Vui lòng thử lại.'
    if code == ErrorCode.UPSTREAM_ERROR:
        return f'Plane tạm thời lỗi hoặc mất kết nối khi đọc {what}. Vui lòng thử lại.'
    return f'Dữ liệu {what} từ Plane chưa đầy đủ (mã {failure.reason}). Vui lòng thử lại.'


def _failure_details(failure: ReadFailure | None) -> dict[str, Any] | None:
    if failure is None:
        return None
    out: dict[str, Any] = {'cause': failure.code.value, 'reason': failure.reason}
    if failure.retry_after_s is not None:
        out['retry_after_s'] = failure.retry_after_s
    return out


@dataclass(frozen=True)
class MemberOption:
    member_id: str
    full_name: str
    role: ApproverRole | None = None     # CHỈ HIỂN THỊ ở màn hình đăng nhập (vai trò cao nhất theo role mapping hiện có);
    #                                      không cấp quyền — mở dự án / duyệt / F07 / F08 vẫn xác minh lại từng dự án.
    scope: str | None = None             # CHỈ HIỂN THỊ: phạm vi cao nhất (WORKSPACE_OWNER > PROJECT_ADMIN)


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
    scope: str | None = None             # CHỈ HIỂN THỊ: 'WORKSPACE_OWNER' | 'PROJECT_ADMIN'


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
    generations: dict[str, str | None] = field(default_factory=dict)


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


__all__ = ['AgentBackend', 'AgentActor', 'ActorDirectory', 'PlaneRoleDirectory', 'taskmate_role_from_plane', 'management_scope', 'scope_label',
           'UnavailableLLM', 'DEFAULT_ACTORS', 'MAPPING_NOTES',
           'describe_state', 'MemberOption', 'MemberLoginView', 'MyProject', 'MyProjectsView']
