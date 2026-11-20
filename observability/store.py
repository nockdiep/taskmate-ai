"""Lưu trace_events / audit_events trong SQLite (stdlib sqlite3).

- trace_events: event_id UNIQUE — ghi lại cùng event_id → bỏ qua, không nhân đôi (retry an toàn).
- audit_events: audit_id UNIQUE là khóa idempotency; event_id chỉ là liên kết tới trace (nhiều audit
  được nối cùng một event). Ghi lại cùng audit_id với nội dung KHÁC → AuditConflictError (không nuốt im lặng).
- Thời gian lưu dạng ISO UTC cố định 'YYYY-MM-DDTHH:MM:SS.ffffffZ' để so sánh chuỗi = so sánh thời gian.
- trace_events có cột expires_at = occurred_at + 30 ngày (D24); purge_expired(now) xóa theo cột này.
- audit_events chỉ ghi thêm: trigger chặn UPDATE/DELETE; không có hàm xóa.
- An toàn luồng: một kết nối dùng chung, mọi thao tác đi qua một khóa; WAL + busy_timeout để
  process khác (F08) cùng ghi vào file DB.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from shared.models import AuditEvent, EventEnvelope, EventType

TRACE_RETENTION = timedelta(days=30)  # D24
_TS_FMT = '%Y-%m-%dT%H:%M:%S.%fZ'


def ts(value: datetime) -> str:
    """datetime có múi giờ → chuỗi UTC độ dài cố định (dùng cho cột thời gian)."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('datetime phải có múi giờ (D08)')
    return value.astimezone(timezone.utc).strftime(_TS_FMT)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, _TS_FMT).replace(tzinfo=timezone.utc)


_EVENT_TYPES_SQL = ', '.join(f"'{e.value}'" for e in EventType)

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS trace_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL UNIQUE,
    schema_version  TEXT NOT NULL,
    event_type      TEXT NOT NULL CHECK (event_type IN ({_EVENT_TYPES_SQL})),
    occurred_at     TEXT NOT NULL,
    trace_id        TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    span_id         TEXT,
    parent_span_id  TEXT,
    thread_id       TEXT,
    action_id       TEXT,
    project_id      TEXT,
    actor_ref       TEXT,
    payload_json    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    expires_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_trace_events_trace    ON trace_events (trace_id, occurred_at);
CREATE INDEX IF NOT EXISTS ix_trace_events_run      ON trace_events (run_id, occurred_at);
CREATE INDEX IF NOT EXISTS ix_trace_events_action   ON trace_events (action_id, occurred_at);
CREATE INDEX IF NOT EXISTS ix_trace_events_occurred ON trace_events (occurred_at);
CREATE INDEX IF NOT EXISTS ix_trace_events_expires  ON trace_events (expires_at);

CREATE TABLE IF NOT EXISTS audit_events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id            TEXT NOT NULL UNIQUE,
    event_id            TEXT NOT NULL,
    action_id           TEXT,
    revision            INTEGER,
    actor_ref           TEXT NOT NULL,
    event_type          TEXT NOT NULL,
    before_fingerprint  TEXT,
    after_fingerprint   TEXT,
    result              TEXT NOT NULL,
    occurred_at         TEXT NOT NULL,
    recorded_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_events_action   ON audit_events (action_id, occurred_at);
CREATE INDEX IF NOT EXISTS ix_audit_events_occurred ON audit_events (occurred_at);
CREATE INDEX IF NOT EXISTS ix_audit_events_event    ON audit_events (event_id);
CREATE TRIGGER IF NOT EXISTS trg_audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events chỉ được ghi thêm'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events không được xóa'); END;
-- INSERT OR REPLACE xóa dòng cũ mà KHÔNG kích hoạt trigger DELETE (recursive_triggers tắt mặc định) →
-- chặn mọi INSERT trùng audit_id ngay từ đầu, kể cả từ kết nối/process khác.
CREATE TRIGGER IF NOT EXISTS trg_audit_events_no_replace BEFORE INSERT ON audit_events
WHEN EXISTS (SELECT 1 FROM audit_events WHERE audit_id = NEW.audit_id)
BEGIN SELECT RAISE(ABORT, 'audit_events chỉ được ghi thêm: audit_id đã tồn tại'); END;
"""

_TRACE_COLS = ('event_id, schema_version, event_type, occurred_at, trace_id, run_id, span_id, '
               'parent_span_id, thread_id, action_id, project_id, actor_ref, payload_json')
_AUDIT_COLS = ('audit_id, event_id, action_id, revision, actor_ref, event_type, before_fingerprint, '
               'after_fingerprint, result, occurred_at')


class AuditConflictError(RuntimeError):
    """audit_id đã tồn tại với nội dung khác — audit bất biến, không ghi đè và không bỏ qua im lặng."""


class TraceConflictError(RuntimeError):
    """event_id đã thuộc về một sự kiện logic KHÁC (khác event_type/trace/run/action) — không bỏ qua im lặng."""


def _audit_event_id_is_unique(conn: sqlite3.Connection) -> bool:
    """DB tạo bởi bản cũ có UNIQUE(event_id) trên audit_events (làm mất audit thứ hai nối cùng event)."""
    for idx in conn.execute("PRAGMA index_list('audit_events')").fetchall():
        if idx['unique']:
            cols = [c['name'] for c in conn.execute(f"PRAGMA index_info('{idx['name']}')").fetchall()]
            if cols == ['event_id']:
                return True
    return False


class TraceStore:
    """Kho trace/audit trên một file SQLite. Dùng ':memory:' cho test nhanh."""

    def __init__(self, path: str | Path, *, retention: timedelta = TRACE_RETENTION):
        self.path = str(path)
        self.retention = retention
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10,
                                     isolation_level=None)  # autocommit; transaction tự quản
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute('PRAGMA busy_timeout = 10000')
            if self.path != ':memory:':
                self._conn.execute('PRAGMA journal_mode = WAL')
            self._conn.executescript(SCHEMA_SQL)
            if _audit_event_id_is_unique(self._conn):
                raise RuntimeError(f'{self.path}: bảng audit_events tạo bởi phiên bản cũ (UNIQUE event_id). '
                                   'DB dev: xóa file và chạy lại; DB có dữ liệu thật: báo Nhánh 5 để migrate.')

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ ghi
    def insert_event(self, env: EventEnvelope, *, parent_span_id: str | None = None,
                     recorded_at: datetime | None = None) -> bool:
        """Ghi một envelope. True = đã ghi mới; False = event_id đã có (bỏ qua)."""
        now = recorded_at or datetime.now(timezone.utc)
        payload_json = json.dumps(env.payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        row = (env.event_id, env.schema_version, env.event_type.value, ts(env.occurred_at), env.trace_id,
               env.run_id, env.span_id, parent_span_id, env.thread_id, env.action_id, env.project_id,
               env.actor_ref, payload_json, ts(now), ts(env.occurred_at + self.retention))
        with self._lock:
            cur = self._conn.execute(
                f'INSERT OR IGNORE INTO trace_events ({_TRACE_COLS}, recorded_at, expires_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
            return cur.rowcount == 1

    def insert_audit(self, ev: AuditEvent, *, recorded_at: datetime | None = None) -> bool:
        """Ghi một AuditEvent. True = ghi mới; False = cùng audit_id và CÙNG nội dung đã có (retry).
        Cùng audit_id nhưng nội dung khác → AuditConflictError."""
        now = recorded_at or datetime.now(timezone.utc)
        row = (ev.audit_id, ev.event_id, ev.action_id, ev.revision, ev.actor_ref, ev.event_type,
               ev.before_fingerprint, ev.after_fingerprint, ev.result, ts(ev.occurred_at), ts(now))
        with self._lock:
            try:
                self._conn.execute(
                    f'INSERT INTO audit_events ({_AUDIT_COLS}, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)', row)
                return True
            except sqlite3.IntegrityError as e:  # trigger no_replace hoặc UNIQUE(audit_id): đã có bản ghi
                error = e
                existing = self.audit_by_id(ev.audit_id)
        if existing is None:  # lỗi ràng buộc khác (không phải trùng audit_id) → ném nguyên lỗi
            raise error
        if existing != ev:
            raise AuditConflictError(f'audit_id {ev.audit_id} đã tồn tại với nội dung khác')
        return False

    def event_by_id(self, event_id: str) -> EventEnvelope | None:
        with self._lock:
            r = self._conn.execute(f'SELECT {_TRACE_COLS} FROM trace_events WHERE event_id = ?', (event_id,)).fetchone()
        return _row_to_envelope(r) if r is not None else None

    def audit_by_id(self, audit_id: str) -> AuditEvent | None:
        with self._lock:
            r = self._conn.execute(f'SELECT {_AUDIT_COLS} FROM audit_events WHERE audit_id = ?', (audit_id,)).fetchone()
        return _row_to_audit(r) if r is not None else None

    # ------------------------------------------------------------------ đọc
    def _events(self, where: str, args: tuple[Any, ...], limit: int | None) -> list[EventEnvelope]:
        sql = f'SELECT {_TRACE_COLS} FROM trace_events WHERE {where} ORDER BY occurred_at, seq'
        if limit is not None:
            sql += f' LIMIT {int(limit)}'
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_envelope(r) for r in rows]

    def events_by_trace(self, trace_id: str, limit: int | None = None) -> list[EventEnvelope]:
        return self._events('trace_id = ?', (trace_id,), limit)

    def events_by_run(self, run_id: str, limit: int | None = None) -> list[EventEnvelope]:
        return self._events('run_id = ?', (run_id,), limit)

    def events_by_action(self, action_id: str, limit: int | None = None) -> list[EventEnvelope]:
        return self._events('action_id = ?', (action_id,), limit)

    def span_parents(self, trace_id: str) -> dict[str, str | None]:
        """span_id → parent_span_id của một trace (để UI dựng cây span)."""
        with self._lock:
            rows = self._conn.execute(
                'SELECT DISTINCT span_id, parent_span_id FROM trace_events WHERE trace_id = ? AND span_id IS NOT NULL',
                (trace_id,)).fetchall()
        return {r['span_id']: r['parent_span_id'] for r in rows}

    def audits(self, *, action_id: str | None = None, event_id: str | None = None,
               limit: int | None = None) -> list[AuditEvent]:
        sql = f'SELECT {_AUDIT_COLS} FROM audit_events'
        where, args = [], []
        if action_id is not None:
            where.append('action_id = ?')
            args.append(action_id)
        if event_id is not None:
            where.append('event_id = ?')
            args.append(event_id)
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY occurred_at, seq'
        if limit is not None:
            sql += f' LIMIT {int(limit)}'
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        return [_row_to_audit(r) for r in rows]

    def count(self, table: str) -> int:
        if table not in ('trace_events', 'audit_events'):
            raise ValueError(table)
        with self._lock:
            return self._conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    # ------------------------------------------------------------------ retention
    def purge_expired(self, now: datetime) -> int:
        """Xóa trace_events đã quá hạn lưu (expires_at <= now). KHÔNG đụng audit_events."""
        with self._lock:
            cur = self._conn.execute('DELETE FROM trace_events WHERE expires_at <= ?', (ts(now),))
            return cur.rowcount


def _row_to_audit(r: sqlite3.Row) -> AuditEvent:
    return AuditEvent(**{**dict(r), 'occurred_at': parse_ts(r['occurred_at'])})


def _row_to_envelope(r: sqlite3.Row) -> EventEnvelope:
    return EventEnvelope(
        event_id=r['event_id'], schema_version=r['schema_version'], event_type=r['event_type'],
        occurred_at=parse_ts(r['occurred_at']), trace_id=r['trace_id'], run_id=r['run_id'],
        span_id=r['span_id'], thread_id=r['thread_id'], action_id=r['action_id'],
        project_id=r['project_id'], actor_ref=r['actor_ref'], payload=json.loads(r['payload_json']))


# ---------------------------------------------------------------------- kho mặc định
_default: TraceStore | None = None
_default_lock = threading.Lock()


def get_store() -> TraceStore:
    """Kho mặc định, mở theo shared.config.load_settings().sqlite_db_path ở lần gọi đầu."""
    global _default
    with _default_lock:
        if _default is None:
            from shared.config import load_settings
            _default = TraceStore(load_settings().sqlite_db_path)
        return _default


def set_default_store(store: TraceStore | None) -> TraceStore | None:
    """Đổi kho mặc định (test dùng DB tạm). Trả về kho cũ để khôi phục."""
    global _default
    with _default_lock:
        old, _default = _default, store
        return old
