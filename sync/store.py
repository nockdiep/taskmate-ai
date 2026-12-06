"""SQLite read model (V3.2 §5–6): sync_generations / sync_heads / sync_entities / worker_leases.

- Publish nguyên tử: generation STAGING → PUBLISHED + đổi head trong MỘT transaction ngắn; không gọi mạng trong
  transaction (service đọc Plane xong mới ghi).
- Giữ tối đa 2 generation PUBLISHED/project; generation đang active không bao giờ bị xóa.
- Lỗi/thiếu trang → generation FAILED, head giữ snapshot cũ (stale/degraded), backoff.
- Lease theo workspace + worker_kind có fencing token tăng dần; claim bằng BEGIN IMMEDIATE.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

KINDS = ('MEMBER', 'WORK_ITEM', 'STATE', 'CYCLE', 'LABEL')
KEEP_PUBLISHED = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_generations (
    workspace TEXT NOT NULL, project_id TEXT NOT NULL, generation_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('STAGING','PUBLISHED','FAILED','RETIRED')),
    mode TEXT NOT NULL CHECK (mode IN ('FULL','FAST')),
    started_at TEXT NOT NULL, completed_at TEXT, error_code TEXT, page_count INTEGER NOT NULL DEFAULT 0,
    entity_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace, project_id, generation_id));
CREATE TABLE IF NOT EXISTS sync_heads (
    workspace TEXT NOT NULL, project_id TEXT NOT NULL, active_generation_id TEXT,
    last_success_at TEXT, last_attempt_at TEXT, last_full_at TEXT, failures INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT, last_error_code TEXT,
    PRIMARY KEY (workspace, project_id));
CREATE TABLE IF NOT EXISTS sync_entities (
    workspace TEXT NOT NULL, project_id TEXT NOT NULL, generation_id TEXT NOT NULL, kind TEXT NOT NULL,
    entity_id TEXT NOT NULL, payload_json TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (workspace, project_id, generation_id, kind, entity_id));
CREATE TABLE IF NOT EXISTS sync_kind_observations (
    workspace TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (workspace, project_id, generation_id, kind));
CREATE TABLE IF NOT EXISTS worker_leases (
    workspace TEXT NOT NULL, worker_kind TEXT NOT NULL, owner_id TEXT NOT NULL, expires_at TEXT NOT NULL,
    fencing_token INTEGER NOT NULL, PRIMARY KEY (workspace, worker_kind));
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class SyncStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ':memory:':
                self._conn.execute('PRAGMA journal_mode=WAL')
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ generation lifecycle

    def _require_lease(self, workspace, owner_id, fencing_token, now):
        if owner_id is None and fencing_token is None:
            return
        if owner_id is None or fencing_token is None:
            raise ValueError('INVALID_FENCING')
        if not self.lease_valid(
            workspace, 'sync', owner_id, fencing_token, now
        ):
            raise ValueError('LEASE_LOST')

    def _discard_staging_locked(self, workspace, project_id, generation_id, now):
        cur = self._conn.execute(
            "UPDATE sync_generations SET status='FAILED', "
            "completed_at=?, error_code='ABANDONED' "
            "WHERE workspace=? AND project_id=? AND generation_id=? "
            "AND status='STAGING'",
            (_iso(now), workspace, project_id, generation_id)
        )
        if cur.rowcount != 1:
            return
        for table in ('sync_entities', 'sync_kind_observations'):
            self._conn.execute(
                f'DELETE FROM {table} WHERE workspace=? '
                'AND project_id=? AND generation_id=?',
                (workspace, project_id, generation_id)
            )

    def discard_staging(self, workspace, project_id, generation_id, now):
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                self._discard_staging_locked(
                    workspace, project_id, generation_id, now
                )
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    def begin(self, workspace: str, project_id: str, mode: str,
              now: datetime, *, owner_id=None,
              fencing_token=None, clock=None) -> str:
        gen = uuid.uuid4().hex
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                now = clock() if clock is not None else now
                self._require_lease(
                    workspace, owner_id, fencing_token, now
                )
                if fencing_token is not None:
                    abandoned = self._conn.execute(
                        "SELECT generation_id FROM sync_generations "
                        "WHERE workspace=? AND project_id=? "
                        "AND status='STAGING'",
                        (workspace, project_id)
                    ).fetchall()
                    for row in abandoned:
                        self._discard_staging_locked(
                            workspace, project_id,
                            row['generation_id'], now
                        )
                self._conn.execute(
                    'INSERT INTO sync_generations '
                    '(workspace, project_id, generation_id, status, mode, started_at) '
                    "VALUES (?,?,?,'STAGING',?,?)",
                    (workspace, project_id, gen, mode, _iso(now))
                )
                self._conn.execute(
                    'INSERT INTO sync_heads '
                    '(workspace, project_id, last_attempt_at) VALUES (?,?,?) '
                    'ON CONFLICT(workspace, project_id) DO UPDATE SET '
                    'last_attempt_at=excluded.last_attempt_at',
                    (workspace, project_id, _iso(now))
                )
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise
        return gen

    def stage(self, workspace: str, project_id: str, generation_id: str, kind: str,
              rows: Iterable[tuple[str, str]], fetched_at: datetime) -> int:
        """Ghi entity vào generation STAGING (một transaction). rows = (entity_id, payload_json)."""
        if kind not in KINDS:
            raise ValueError(f'kind không hỗ trợ: {kind}')
        data = [(workspace, project_id, generation_id, kind, eid, payload, _iso(fetched_at)) for eid, payload in rows]
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                st = self._conn.execute('SELECT status FROM sync_generations WHERE workspace=? AND project_id=? AND '
                                        'generation_id=?', (workspace, project_id, generation_id)).fetchone()
                if st is None or st['status'] != 'STAGING':
                    raise ValueError('generation không ở trạng thái STAGING')
                self._conn.executemany('INSERT INTO sync_entities VALUES (?,?,?,?,?,?,?)', data)
                self._conn.execute(
                    'INSERT INTO sync_kind_observations VALUES (?,?,?,?,?)',
                    (workspace, project_id, generation_id, kind, _iso(fetched_at))
                )
                self._conn.execute('UPDATE sync_generations SET entity_count = entity_count + ? WHERE workspace=? AND '
                                   'project_id=? AND generation_id=?', (len(data), workspace, project_id, generation_id))
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise
        return len(data)

    def carry_over(self, workspace: str, project_id: str,
                   generation_id: str, kinds: Iterable[str]) -> bool:
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                head = self.head(workspace, project_id)
                active = head.get('active_generation_id') if head else None
                target = self._conn.execute(
                    "SELECT status FROM sync_generations "
                    "WHERE workspace=? AND project_id=? AND generation_id=?",
                    (workspace, project_id, generation_id)
                ).fetchone()

                if not active or target is None or target['status'] != 'STAGING':
                    self._conn.execute('ROLLBACK')
                    return False

                for kind in kinds:
                    cur = self._conn.execute(
                        'INSERT INTO sync_kind_observations '
                        'SELECT workspace, project_id, ?, kind, fetched_at '
                        'FROM sync_kind_observations WHERE workspace=? '
                        'AND project_id=? AND generation_id=? AND kind=?',
                        (generation_id, workspace, project_id, active, kind)
                    )
                    if cur.rowcount != 1:
                        self._conn.execute('ROLLBACK')
                        return False

                    copied = self._conn.execute(
                        'INSERT INTO sync_entities '
                        'SELECT workspace, project_id, ?, kind, entity_id, '
                        'payload_json, fetched_at FROM sync_entities '
                        'WHERE workspace=? AND project_id=? '
                        'AND generation_id=? AND kind=?',
                        (generation_id, workspace, project_id, active, kind)
                    )
                    self._conn.execute(
                        'UPDATE sync_generations SET entity_count=entity_count+? '
                        'WHERE workspace=? AND project_id=? AND generation_id=?',
                        (copied.rowcount, workspace, project_id, generation_id)
                    )

                self._conn.execute('COMMIT')
                return True
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    def publish(self, workspace: str, project_id: str,
                generation_id: str, now: datetime, *,
                page_count: int, full: bool,
                owner_id: str | None = None,
                fencing_token: int | None = None, clock=None) -> None:
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                now = clock() if clock is not None else now
                self._require_lease(
                    workspace, owner_id, fencing_token, now
                )
                cur = self._conn.execute(
                    "UPDATE sync_generations SET status='PUBLISHED', completed_at=?, page_count=? WHERE workspace=? AND "
                    "project_id=? AND generation_id=? AND status='STAGING'",
                    (_iso(now), page_count, workspace, project_id, generation_id))
                if cur.rowcount != 1:
                    raise ValueError('generation không còn STAGING')
                self._conn.execute(
                    'UPDATE sync_heads SET active_generation_id=?, last_success_at=?, failures=0, next_attempt_at=NULL, '
                    'last_error_code=NULL' + (', last_full_at=?' if full else '') +
                    ' WHERE workspace=? AND project_id=?',
                    (generation_id, _iso(now), *((_iso(now),) if full else ()), workspace, project_id))
                old = [r['generation_id'] for r in self._conn.execute(
                    "SELECT generation_id FROM sync_generations "
                    "WHERE workspace=? AND project_id=? "
                    "AND status='PUBLISHED' AND generation_id<>? "
                    "ORDER BY completed_at DESC, generation_id DESC",
                    (workspace, project_id, generation_id)
                )][KEEP_PUBLISHED - 1:]
                for gen in old:
                    self._conn.execute("UPDATE sync_generations SET status='RETIRED' WHERE workspace=? AND "
                                       'project_id=? AND generation_id=?', (workspace, project_id, gen))
                stale = [r['generation_id'] for r in self._conn.execute(
                    "SELECT generation_id FROM sync_generations WHERE workspace=? AND project_id=? AND status IN "
                    "('RETIRED','FAILED')", (workspace, project_id))]
                for gen in stale:
                    self._conn.execute(
                        'DELETE FROM sync_kind_observations WHERE workspace=? '
                        'AND project_id=? AND generation_id=?',
                        (workspace, project_id, gen)
                    )
                    self._conn.execute('DELETE FROM sync_entities WHERE workspace=? AND project_id=? AND generation_id=?',
                                       (workspace, project_id, gen))
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    def fail(self, workspace: str, project_id: str, generation_id: str, now: datetime, *, error_code: str,
             backoff_s: float, owner_id=None, fencing_token=None, clock=None) -> None:
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                now = clock() if clock is not None else now
                self._require_lease(
                    workspace, owner_id, fencing_token, now
                )
                cur = self._conn.execute(
                    "UPDATE sync_generations SET status='FAILED', completed_at=?, error_code=? WHERE "
                    "workspace=? AND project_id=? AND generation_id=? AND status='STAGING'",
                    (_iso(now), error_code[:60], workspace, project_id, generation_id)
                )

                if cur.rowcount != 1:
                    self._conn.execute('COMMIT')
                    return

                self._conn.execute(
                    'DELETE FROM sync_kind_observations WHERE workspace=? '
                    'AND project_id=? AND generation_id=?',
                    (workspace, project_id, generation_id)
                )

                self._conn.execute(
                    'DELETE FROM sync_entities WHERE workspace=? '
                    'AND project_id=? AND generation_id=?',
                    (workspace, project_id, generation_id)
                )

                self._conn.execute(
                    'UPDATE sync_heads SET failures=failures+1, next_attempt_at=?, last_error_code=? '
                    'WHERE workspace=? AND project_id=?',
                    (_iso(now + timedelta(seconds=backoff_s)),
                     error_code[:60], workspace, project_id)
                )

                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    # ------------------------------------------------------------------ đọc

    def head(self, workspace: str, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM sync_heads WHERE workspace=? AND project_id=?',
                                     (workspace, project_id)).fetchone()
        return dict(row) if row else None

    def snapshot_info(self, workspace: str, project_id: str) -> dict[str, Any] | None:
        """{generation_id, observed_at(datetime), mode, page_count} của generation active, hoặc None."""
        with self._lock:
            row = self._conn.execute(
                'SELECT g.generation_id, g.completed_at, g.mode, g.page_count FROM sync_heads h JOIN sync_generations g '
                'ON g.workspace=h.workspace AND g.project_id=h.project_id AND g.generation_id=h.active_generation_id '
                "WHERE h.workspace=? AND h.project_id=? AND g.status='PUBLISHED'", (workspace, project_id)).fetchone()
        if row is None:
            return None
        return {'generation_id': row['generation_id'], 'observed_at': _dt(row['completed_at']), 'mode': row['mode'],
                'page_count': row['page_count']}

    def entities(self, workspace: str, project_id: str, kind: str,
                 generation_id: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        with self._lock:
            self._conn.execute('BEGIN')
            try:
                if generation_id is None:
                    info = self.snapshot_info(workspace, project_id)
                else:
                    row = self._conn.execute(
                        "SELECT generation_id, completed_at, mode, page_count "
                        "FROM sync_generations WHERE workspace=? AND project_id=? "
                        "AND generation_id=? AND status='PUBLISHED'",
                        (workspace, project_id, generation_id)
                    ).fetchone()
                    info = None if row is None else {
                        'generation_id': row['generation_id'],
                        'observed_at': _dt(row['completed_at']),
                        'mode': row['mode'],
                        'page_count': row['page_count']
                    }

                if info is None:
                    self._conn.execute('COMMIT')
                    return [], None

                observation = self._conn.execute(
                    'SELECT fetched_at FROM sync_kind_observations '
                    'WHERE workspace=? AND project_id=? '
                    'AND generation_id=? AND kind=?',
                    (workspace, project_id, info['generation_id'], kind)
                ).fetchone()

                if observation is None:
                    self._conn.execute('COMMIT')
                    return [], None

                info['observed_at'] = _dt(observation['fetched_at'])

                rows = self._conn.execute(
                    'SELECT payload_json FROM sync_entities WHERE workspace=? '
                    'AND project_id=? AND generation_id=? AND kind=? ORDER BY entity_id',
                    (workspace, project_id, info['generation_id'], kind)
                ).fetchall()
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

        payloads = [json.loads(r['payload_json']) for r in rows]
        if kind == 'WORK_ITEM':
            for p in payloads:
                if 'assignees_known' not in p:
                    # WI-01: row ghi trước khi có cờ — mapper cũ đổi thiếu/null thành [] nên [] KHÔNG chứng minh
                    # "đã xác nhận chưa gán". Danh sách khác rỗng thì nguồn chắc chắn đã trả assignees.
                    p['assignees_known'] = bool(p.get('assignee_ids'))
        return payloads, info

    def generations(self, workspace: str, project_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                'SELECT * FROM sync_generations WHERE workspace=? AND project_id=? ORDER BY started_at',
                (workspace, project_id))]

    # ------------------------------------------------------------------ lease + fencing

    def claim_lease(self, workspace: str, worker_kind: str, owner_id: str, now: datetime, ttl_s: float) -> int | None:
        """Fencing token (tăng dần) nếu giành/gia hạn được lease; None nếu owner khác đang giữ lease còn hạn."""
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                row = self._conn.execute('SELECT * FROM worker_leases WHERE workspace=? AND worker_kind=?',
                                         (workspace, worker_kind)).fetchone()
                expires = _iso(now + timedelta(seconds=ttl_s))
                if row is None:
                    token = 1
                    self._conn.execute('INSERT INTO worker_leases VALUES (?,?,?,?,?)',
                                       (workspace, worker_kind, owner_id, expires, token))
                elif row['owner_id'] == owner_id or _dt(row['expires_at']) <= now:
                    token = row['fencing_token'] + (
                        0 if row['owner_id'] == owner_id
                        and _dt(row['expires_at']) > now else 1
                    )
                    self._conn.execute('UPDATE worker_leases SET owner_id=?, expires_at=?, fencing_token=? WHERE '
                                       'workspace=? AND worker_kind=?', (owner_id, expires, token, workspace, worker_kind))
                else:
                    self._conn.execute('COMMIT')
                    return None
                self._conn.execute('COMMIT')
                return token
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    def lease_valid(self, workspace: str, worker_kind: str, owner_id: str, token: int, now: datetime) -> bool:
        with self._lock:
            row = self._conn.execute('SELECT * FROM worker_leases WHERE workspace=? AND worker_kind=?',
                                     (workspace, worker_kind)).fetchone()
        return bool(row and row['owner_id'] == owner_id and row['fencing_token'] == token and _dt(row['expires_at']) > now)

    def release_lease(self, workspace: str, worker_kind: str, owner_id: str) -> None:
        with self._lock:
            self._conn.execute(
                'UPDATE worker_leases SET expires_at=? '
                'WHERE workspace=? AND worker_kind=? AND owner_id=?',
                ('1970-01-01T00:00:00+00:00',
                 workspace, worker_kind, owner_id)
            )
