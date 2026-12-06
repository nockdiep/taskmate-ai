"""Ghép các tầng V3.2 theo cờ (mặc định TẮT — không cờ nào bật thì runtime y hệt V2):

- TASKMATE_CACHE_ENABLED     → SyncStore + CachedPlaneRead (PREFER_LOCAL) cho Agent/F03 và view Dashboard/Work Items.
- TASKMATE_SYNC_ENABLED      → SyncWorker nền (FAST 300s, FULL 900s, ≤3 project song song, nhường chat).
- TASKMATE_PROACTIVE_ENABLED → detector sau mỗi lần publish + ProactiveWorker (Agent nền READ-only, cùng provider LLM).
- TASKMATE_PLANNING_ENABLED  → Planning/Replanning (runtime/wiring.build_runtime).

Worker chạy dưới dạng thread trong process UI/backend (process này vốn chỉ có READ credential — G07). Tách process
riêng là bước sau (ghi rõ trong báo cáo). F07/F08 không bao giờ dùng cache.
"""
from __future__ import annotations

import math
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable


class InteractiveGate:
    """Đếm lượt tương tác đang chạy (chat/F02/trả lời/quyết định) — worker nền hoãn việc mới khi > 0 (ưu tiên chat)."""

    _WRAPPED = ('start_turn', 'start_meeting', 'resume_user_reply', 'submit_review')

    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def busy(self) -> bool:
        return self._n > 0

    def __enter__(self):
        with self._lock:
            self._n += 1
        return self

    def __exit__(self, *_: Any) -> None:
        with self._lock:
            self._n -= 1

    # Yêu cầu UI chờ dữ liệu (đọc Plane/cache) — cũng là tương tác: Sync/Proactive nền không bắt đầu chu kỳ/job mới khi
    # người dùng đang chờ trang (không chặn/huỷ việc đang chạy; chỉ nhường lượt kế tiếp).
    UI_READS = ('list_login_members', 'login_member_with_overview', 'list_my_projects', 'select_project',
                'workspace_overview_views', 'dashboard_views', 'get_work_items_view', 'get_review_view',
                'get_result_view', 'list_alerts', 'act_on_alert')

    def wrap(self, runner: Any, names: Iterable[str] | None = None) -> None:
        for name in (self._WRAPPED if names is None else names):
            orig = getattr(runner, name, None)
            if orig is None:
                continue

            def wrapped(*a: Any, _orig=orig, **k: Any):
                with self:
                    return _orig(*a, **k)
            setattr(runner, name, wrapped)


def flag(name: str) -> bool:
    return (os.getenv(name) or '').strip().lower() in ('1', 'true', 'yes', 'on')


@dataclass
class V3Services:
    workspace: str
    gateway: Any = None
    sync_store: Any = None
    sync_service: Any = None
    sync_worker: Any = None
    alerts: Any = None
    proactive: Any = None
    proactive_worker: Any = None
    flags: dict[str, bool] = field(default_factory=dict)

    @property
    def any_enabled(self) -> bool:
        return any(v for k, v in self.flags.items() if not k.startswith('_'))

    def wiring(self) -> dict[str, str]:
        out = {f'v3_{k}': ('ON' if v else 'OFF') for k, v in self.flags.items() if not k.startswith('_')}
        if self.gateway is not None:
            out['v3_cache_stats'] = str(self.gateway.stats)
        return out

    def start(self) -> None:
        if self.sync_worker is not None:
            self.sync_worker.start()
        if self.proactive_worker is not None:
            self.proactive_worker.start()

    def close(self) -> None:
        if self.flags.get('_closed'):
            return
        stopped = True
        for worker in (self.sync_worker, self.proactive_worker):
            if worker is not None:
                if worker.stop() is False:
                    stopped = False
        if not stopped:
            raise RuntimeError('V3_WORKERS_STILL_RUNNING')
        for store in (self.alerts, self.sync_store):
            if store is not None:
                store.close()
        self.flags['_closed'] = True


def build_v3(*, data_dir: str | Path, live_plane: Any, project_ids: Callable[[], Iterable[str]],
             interactive_busy: Callable[[], bool], workspace: str | None = None,
             analyzer_factory: Callable[[Any], Callable[[dict], dict] | None] | None = None,
             trace: Any = None) -> V3Services:
    """analyzer_factory(gateway_or_live_plane) → analyzer cho job nền (None = chỉ tín hiệu detector).
    trace: runtime.proactive_trace.ProactiveTrace — audit P06 / job nền (None = không ghi)."""
    flags = {'cache': flag('TASKMATE_CACHE_ENABLED'), 'sync': flag('TASKMATE_SYNC_ENABLED'),
             'proactive': flag('TASKMATE_PROACTIVE_ENABLED'), 'planning': flag('TASKMATE_PLANNING_ENABLED')}
    ws = workspace or os.getenv('PLANE_WORKSPACE_SLUG') or 'local'
    v3 = V3Services(workspace=ws, flags=flags)
    if not (flags['cache'] or flags['sync'] or flags['proactive']):
        return v3
    from sync.read_adapter import CachedPlaneRead
    from sync.service import SyncService, SyncWorker
    from sync.store import SyncStore

    data = Path(data_dir)
    v3.sync_store = SyncStore(data / 'v3_sync.sqlite3')
    if flags['cache']:
        v3.gateway = CachedPlaneRead(live_plane, v3.sync_store, workspace=ws, mode='PREFER_LOCAL')
    on_published = None
    if flags['proactive']:
        from proactive.service import ProactiveService, ProactiveWorker
        from proactive.store import AlertStore
        auto = (os.getenv('TASKMATE_PROACTIVE_AUTO_ANALYZE') or '1').strip().lower() not in ('0', 'false', 'no', 'off')
        flags['proactive_auto_analyze'] = auto
        cap = (os.getenv('TASKMATE_PROACTIVE_AUTO_BUDGET_USD') or '').strip()
        v3.alerts = AlertStore(data / 'v3_alerts.sqlite3', auto_analyze=auto,
                               auto_budget_usd=_env_float('TASKMATE_PROACTIVE_AUTO_BUDGET_USD', 0) if cap else None)
        from agent.state import AgentLimits
        from proactive.service import AGENT_BUDGET_S
        from proactive.store import JOB_LEASE_S
        limits = background_limits(AgentLimits)
        lease_s = max(JOB_LEASE_S, AGENT_BUDGET_S + limits.background_f03_budget_s + limits.interactive_wait_total_s + 30)
        analyzer = analyzer_factory(v3.gateway or live_plane) if analyzer_factory is not None else None
        v3.proactive = ProactiveService(v3.alerts, v3.sync_store, workspace=ws, analyzer=analyzer,
                                        interactive_busy=interactive_busy, trace=trace, lease_s=lease_s)
        v3.proactive_worker = ProactiveWorker(v3.proactive)
        on_published = v3.proactive.on_snapshot_published
    if flags['sync'] or flags['proactive'] or flags['cache']:   # cache không có sync = không bao giờ có snapshot
        v3.sync_service = SyncService(v3.sync_store, live_plane, workspace=ws, project_ids=project_ids,
                                      interactive_busy=interactive_busy, on_published=on_published)
        if flags['sync']:
            v3.sync_worker = SyncWorker(v3.sync_service)
    return v3


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or '').strip()
    try:
        value = float(raw) if raw else default
        if not math.isfinite(value) or value < 0:
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f'{name} phải là số') from None


def f03_parallel_from_env() -> int:
    """TASKMATE_F03_PARALLEL: số lời gọi F03 độc lập chạy đồng thời trong một batch (1–4, mặc định 2)."""
    return int(min(4, max(1, _env_float('TASKMATE_F03_PARALLEL', 2))))


def background_limits(limits_cls):
    """Giới hạn Agent nền: suy luận + đọc Plane ≤ max_run_seconds (60s, ToolBudget); F03 có ngân sách RIÊNG
    (TASKMATE_PROACTIVE_F03_BUDGET_S, mặc định 50s); chờ người dùng chat xong tối đa TASKMATE_PROACTIVE_WAIT_S (20s) mỗi
    lần, tổng TASKMATE_PROACTIVE_WAIT_TOTAL_S (40s) mỗi run. Tổng thời gian job ≤ 60 + 50 + 40 = 150s < JOB_LEASE_S."""
    return limits_cls(read_only=True, planning_enabled=flag('TASKMATE_PLANNING_ENABLED'),
                      background_f03_budget_s=_env_float('TASKMATE_PROACTIVE_F03_BUDGET_S', 50.0),
                      interactive_wait_s=_env_float('TASKMATE_PROACTIVE_WAIT_S', 20.0),
                      interactive_wait_total_s=_env_float('TASKMATE_PROACTIVE_WAIT_TOTAL_S', 40.0),
                      f03_parallel=f03_parallel_from_env())


def background_analyzer_factory(llm: Any, recommender_factory: Callable[[Any], Any] | None, *, trace: Any = None,
                                interactive_busy: Callable[[], bool] | None = None):
    """Agent nền = cùng lõi LangGraph, cùng provider LLM của runtime, entrypoint READ-only, checkpointer riêng (bộ nhớ).

    WI-04: trace (ProactiveTrace) là TraceSink của AgentRunner nền → event Agent thật (bước, tool, token, latency) vào
    CÙNG TraceStore của runtime, cộng kết quả grounding. Runner (và adapter F03) dựng LAZY ở job đầu tiên."""
    def make(plane: Any):
        from agent.graph import AgentDeps
        from agent.runner import AgentRunner
        from agent.state import AgentLimits
        from proactive.service import AgentAnalyzer
        from runtime.wiring import SystemClock

        def runner():
            rec = recommender_factory(plane) if recommender_factory is not None else None
            deps = AgentDeps(plane=plane, llm=llm, clock=SystemClock(), recommender=rec,
                             yield_to_interactive=interactive_busy,
                             limits=background_limits(AgentLimits))
            # không validator/review/executor: BUILD_PROPOSAL fail closed
            return AgentRunner(deps, trace_sink=trace) if trace is not None else AgentRunner(deps)
        return AgentAnalyzer(runner, trace=trace)
    return make
