"""Kho trace cho UI demo: bảng SQLite `trace_events` lưu EventEnvelope (§10.2), đọc theo trace_id.

- Mặc định SQLite in-memory (mỗi DemoBackend một DB). Đặt biến môi trường TASKMATE_UI_TRACE_DB=<file.db> để lưu ra
  file (vd. ghép với thư viện trace chung của nhóm sau này — cùng tên bảng `trace_events`).
- event_id UNIQUE: ghi lại cùng sự kiện không nhân đôi. Index theo trace_id / action_id / project_id.
- purge_older_than(): trace giữ 30 ngày (D24). Payload đã được backend giới hạn ở ID/nhãn/số đếm; không lưu
  chain-of-thought, toàn văn biên bản hay token.
"""
from __future__ import annotations

import sqlite3
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from shared.models import EventEnvelope, EventType

SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL UNIQUE,
    trace_id     TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    thread_id    TEXT,
    action_id    TEXT,
    project_id   TEXT,
    event_type   TEXT NOT NULL,
    actor_ref    TEXT,
    occurred_at  TEXT NOT NULL,
    envelope     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_trace_events_trace ON trace_events(trace_id, seq);
CREATE INDEX IF NOT EXISTS ix_trace_events_action ON trace_events(action_id);
CREATE INDEX IF NOT EXISTS ix_trace_events_project ON trace_events(project_id, seq);
"""


@dataclass(frozen=True)
class TraceSummary:
    trace_id: str
    started_at: datetime
    last_at: datetime
    event_count: int
    counts: dict[str, int]
    action_ids: list[str]
    label: str
    f07_blocked: bool
    hitl_decisions: list[str]
    f08_results: list[str]
    waiting_review: bool
    intents: list[str] = field(default_factory=list)


def summarize(trace_id: str, events: list[EventEnvelope]) -> TraceSummary:
    counts = Counter(e.event_type.value for e in events)
    actions = list(dict.fromkeys(e.action_id for e in events if e.action_id))
    label = next((str(e.payload['title']) for e in events if e.payload.get('title')), '')
    intents = list(dict.fromkeys(str(e.payload['intent']) for e in events
                                 if e.event_type == EventType.AGENT_RUN_STARTED and e.payload.get('intent')))
    decisions = [str(e.payload['decision']) for e in events
                 if e.event_type == EventType.F06_REVIEW and e.payload.get('decision')]
    issued = any(e.event_type == EventType.F06_REVIEW and e.payload.get('status') == 'PENDING_REVIEW' for e in events)
    return TraceSummary(
        trace_id=trace_id, started_at=events[0].occurred_at, last_at=events[-1].occurred_at, event_count=len(events),
        counts=dict(counts), action_ids=actions, label=label or (intents[0] if intents else trace_id),
        f07_blocked=any(e.event_type == EventType.F07_VALIDATION and e.payload.get('passed') is False for e in events),
        hitl_decisions=decisions,
        f08_results=[str(e.payload.get('result')) for e in events if e.event_type == EventType.F08_EXECUTION],
        waiting_review=issued and not decisions, intents=intents)


class SqliteTraceStore:
    def __init__(self, path: str = ':memory:') -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(SCHEMA)

    def append(self, env: EventEnvelope) -> None:
        with self._lock:
            self._db.execute(
                'INSERT OR IGNORE INTO trace_events (event_id, trace_id, run_id, thread_id, action_id, project_id, '
                'event_type, actor_ref, occurred_at, envelope) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (env.event_id, env.trace_id, env.run_id, env.thread_id, env.action_id, env.project_id,
                 env.event_type.value, env.actor_ref, env.occurred_at.isoformat(), env.model_dump_json()))
            self._db.commit()

    def _rows(self, sql: str, args: tuple) -> list[EventEnvelope]:
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [EventEnvelope.model_validate_json(r[0]) for r in rows]

    def get_trace(self, project_id: str, trace_id: str) -> list[EventEnvelope]:
        """Mọi event của trace, theo thứ tự ghi. Lọc theo project để không đọc chéo project."""
        return self._rows('SELECT envelope FROM trace_events WHERE project_id = ? AND trace_id = ? ORDER BY seq',
                          (project_id, trace_id))

    def events_for_project(self, project_id: str, limit: int = 500) -> list[EventEnvelope]:
        rows = self._rows('SELECT envelope FROM trace_events WHERE project_id = ? ORDER BY seq DESC LIMIT ?',
                          (project_id, limit))
        return list(reversed(rows))

    def trace_ids_for_action(self, project_id: str, action_id: str) -> list[str]:
        with self._lock:
            rows = self._db.execute('SELECT trace_id, MIN(seq) FROM trace_events WHERE project_id = ? AND action_id = ? '
                                    'GROUP BY trace_id ORDER BY MIN(seq)', (project_id, action_id)).fetchall()
        return [r[0] for r in rows]

    def list_traces(self, project_id: str, limit: int = 50) -> list[TraceSummary]:
        with self._lock:
            ids = [r[0] for r in self._db.execute(
                'SELECT trace_id FROM trace_events WHERE project_id = ? GROUP BY trace_id ORDER BY MAX(seq) DESC LIMIT ?',
                (project_id, limit)).fetchall()]
        return [summarize(tid, self.get_trace(project_id, tid)) for tid in ids]

    def purge_older_than(self, *, now: datetime, days: int = 30) -> int:
        """D24: trace giữ 30 ngày. Trả số event đã xóa. (Audit không nằm ở đây và không bị xóa.)"""
        cutoff = (now - timedelta(days=days)).isoformat()
        with self._lock:
            cur = self._db.execute('DELETE FROM trace_events WHERE occurred_at < ?', (cutoff,))
            self._db.commit()
            return cur.rowcount

    def count(self) -> int:
        with self._lock:
            return self._db.execute('SELECT COUNT(*) FROM trace_events').fetchone()[0]
