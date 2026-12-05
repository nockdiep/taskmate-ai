"""Alert store (V3.2 §5, §8): alerts / alert_groups / analysis_jobs / group_user_state + Adaptive P06.

- alerts: MỘT dòng cho mỗi (workspace, project, rule, subject) — detector + evidence + vòng đời riêng từng rủi ro
  (resolve/reopen theo đúng rule). Không đổi so với trước.
- alert_groups: đơn vị HIỂN THỊ và PHÂN TÍCH. Mọi rủi ro theo Work Item (P01/P02/P07) của cùng Work Item thuộc một
  nhóm; rule khác (P03) giữ nhóm riêng. Một nhóm = một thẻ, một lượt phân tích Agent tổng hợp.
  group_id của nhóm = alert_id của cảnh báo đầu tiên tạo ra nhóm (dữ liệu cũ: job / dependency / chi phí / trạng thái
  ẩn của cảnh báo đó vẫn trỏ đúng nhóm). Cột `alert_id` của analysis_jobs / analysis_dependencies / analysis_costs
  chứa group_id (tên cột giữ nguyên để không phải đổi cấu trúc dữ liệu cũ).
- Fingerprint nhóm suy ra từ fingerprint TỪNG rủi ro (detectors.group_fingerprint) → P06 theo dõi từng rủi ro: một
  rủi ro đổi / thêm / hết → nhóm đổi fingerprint → phân tích cũ STALE, job cũ SUPERSEDED, job mới (cooldown 30 phút).
  Không rủi ro nào đổi → không phân tích lại (không vòng gọi LLM liên tục).
- Snapshot ĐẦY ĐỦ không còn điều kiện → rủi ro RESOLVED; nhóm RESOLVED khi không còn rủi ro mở. Không resolve từ dữ
  liệu thiếu (service chỉ gọi khi publish).
- Job: claim bằng transaction ngắn + lease + fencing; hoàn tất chỉ khi token và fingerprint nhóm còn khớp; tối đa 2 lần
  thử; mỗi nhóm tối đa một job đang chờ/chạy cho fingerprint hiện hành (unique (nhóm, fingerprint)).
- Trạng thái đọc/ẩn theo từng user và theo nhóm, không đổi trạng thái nghiệp vụ. Ẩn lưu ảnh chụp rủi ro lúc ẩn; nhóm tự
  hiện lại khi có rủi ro mới (rule mới hoặc rủi ro mở lại) hoặc nghiêm trọng hơn.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from proactive.detectors import SEVERITY_RANK, Finding, group_fingerprint, group_key

COOLDOWN_S = 1800.0
MANUAL_REANALYSIS_MIN_S = 600.0      # yêu cầu phân tích lại thủ công: tối thiểu 10 phút/nhóm cảnh báo
MANUAL_REANALYSIS_MAX_PENDING = 10   # tổng job đang chờ tối đa khi nhận yêu cầu thủ công
P02_GRACE_S = 86400.0
MAX_ATTEMPTS = 2
JOB_LEASE_S = 180.0   # ≥ thời gian tối đa một job nền (60s suy luận + 50s F03 + 40s chờ chat + dư) — chống chạy trùng
VISIBILITY = ('VISIBLE', 'HIDDEN', 'ALL')
_ACTIVE = "('QUEUED','RETRY_WAIT','RUNNING')"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project_id TEXT NOT NULL, rule TEXT NOT NULL,
    subject_id TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL, fingerprint TEXT NOT NULL,
    snapshot_id TEXT NOT NULL, evidence_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
    analysis_status TEXT NOT NULL CHECK (analysis_status IN ('PENDING','READY','FAILED','STALE','SKIPPED')),
    analysis_json TEXT, analysis_fingerprint TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    resolved_at TEXT, UNIQUE (workspace, project_id, rule, subject_id));
CREATE TABLE IF NOT EXISTS alert_groups (
    group_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project_id TEXT NOT NULL, group_key TEXT NOT NULL,
    subject_id TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
    severity TEXT NOT NULL, title TEXT NOT NULL, fingerprint TEXT NOT NULL, risks_json TEXT NOT NULL,
    eligible_at TEXT,
    analysis_status TEXT NOT NULL CHECK (analysis_status IN ('PENDING','READY','FAILED','STALE','SKIPPED')),
    analysis_json TEXT, analysis_fingerprint TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    resolved_at TEXT, UNIQUE (workspace, project_id, group_key));
CREATE TABLE IF NOT EXISTS analysis_jobs (
    job_id TEXT PRIMARY KEY, alert_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('QUEUED','RUNNING','SUCCEEDED','RETRY_WAIT','FAILED','SUPERSEDED')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, lease_until TEXT, fencing_token INTEGER
    NOT NULL DEFAULT 0, safe_error_code TEXT, created_at TEXT NOT NULL, UNIQUE (alert_id, fingerprint));
CREATE TABLE IF NOT EXISTS alert_user_state (
    alert_id TEXT NOT NULL, member_id TEXT NOT NULL, read_at TEXT, dismissed_at TEXT,
    PRIMARY KEY (alert_id, member_id));
CREATE TABLE IF NOT EXISTS group_user_state (
    group_id TEXT NOT NULL, member_id TEXT NOT NULL, read_at TEXT, dismissed_at TEXT, dismissed_risks_json TEXT,
    PRIMARY KEY (group_id, member_id));
CREATE TABLE IF NOT EXISTS analysis_dependencies (
    alert_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, digests_json TEXT NOT NULL,
    unknown INTEGER NOT NULL DEFAULT 0, generation_id TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS analysis_costs (
    job_id TEXT NOT NULL, alert_id TEXT NOT NULL, recorded_at TEXT NOT NULL, manual INTEGER NOT NULL,
    outcome TEXT NOT NULL, est_cost_usd REAL, cost_complete INTEGER NOT NULL DEFAULT 0, usage_json TEXT,
    trace_id TEXT);
CREATE INDEX IF NOT EXISTS analysis_costs_at ON analysis_costs (recorded_at);
"""
# analysis_costs: chi phí ƯỚC TÍNH (bảng giá công bố) của MỖI lần chạy job — SUCCEEDED / FAILED / RETRY / DEFERRED /
# SUPERSEDED. Không phải số đã thanh toán. cost_complete=0 khi thiếu telemetry (vd. F03 không báo input token).
# alert_user_state: trạng thái đọc/ẩn THEO CẢNH BÁO của phiên bản trước — chỉ đọc khi chuyển sang group_user_state.
# Cột analysis_* của alerts: dữ liệu phân tích THEO CẢNH BÁO của phiên bản trước — giữ nguyên, phân tích mới ghi ở nhóm.


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _rank(severity: Any) -> int:
    return SEVERITY_RANK.get(severity, len(SEVERITY_RANK))


def _loads(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def is_hidden(dismissed_at: Any, dismissed_risks: dict[str, Any] | None, risks: dict[str, Any]) -> bool:
    """Nhóm đang ẩn với người dùng? Ẩn chỉ còn hiệu lực khi MỌI rủi ro đang mở đã có lúc ẩn (cùng lần xuất hiện —
    `since`) và không nghiêm trọng hơn lúc ẩn. Rủi ro mới / mở lại / nặng hơn → hiện lại."""
    if not dismissed_at:
        return False
    snap = dismissed_risks or {}
    for rule, risk in risks.items():
        before = snap.get(rule)
        if not isinstance(before, dict) or before.get('since') != risk.get('since'):
            return False
        if _rank(risk.get('severity')) < _rank(before.get('severity')):
            return False
    return True


class AlertStore:
    def __init__(self, path: str | Path, *, auto_analyze: bool = True, auto_budget_usd: float | None = None,
                 budget_window_s: float = 86400.0):
        """auto_analyze=False (TASKMATE_PROACTIVE_AUTO_ANALYZE=0): Detector/Sync vẫn cập nhật cảnh báo và P06 vẫn đánh
        dấu STALE, nhưng KHÔNG tự xếp job phân tích AI (không tốn token khi khởi động/đồng bộ). Phân tích chỉ chạy khi
        người dùng yêu cầu từng nhóm (request_reanalysis — có giới hạn tần suất và hàng đợi)."""
        self.path = str(path)
        self.auto_analyze = auto_analyze
        # Giới hạn chi phí ƯỚC TÍNH của job TỰ ĐỘNG trong cửa sổ trượt (mặc định 24h). Chạm giới hạn → worker chỉ nhận job
        # người dùng yêu cầu; job tự động giữ nguyên (không xóa) và chạy tiếp khi cửa sổ trôi qua. None = không giới hạn.
        self.auto_budget_usd = auto_budget_usd
        self.budget_window_s = budget_window_s
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            with self._tx() as c:
                columns = {
                    r['name'] for r in
                    c.execute('PRAGMA table_info(analysis_jobs)')
                }
                if 'last_analysis_started_at' not in columns:
                    c.execute(
                        'ALTER TABLE analysis_jobs ADD COLUMN '
                        'last_analysis_started_at TEXT'
                    )
                # manual=1: job do NGƯỜI DÙNG yêu cầu (request_reanalysis). Tắt phân tích tự động → worker chỉ nhận job
                # manual; job tự động tồn đọng giữ nguyên (không xóa) và chạy tiếp khi bật lại.
                if 'manual' not in columns:
                    c.execute('ALTER TABLE analysis_jobs ADD COLUMN manual INTEGER NOT NULL DEFAULT 0')
                # Nguyên nhân AN TOÀN của lần thất bại gần nhất (stop_reason, phân loại LLM_UNAVAILABLE, answer_limitations,
                # grounding_errors) — để chẩn đoán; không nội dung, không khóa.
                cost_columns = {r['name'] for r in c.execute('PRAGMA table_info(analysis_costs)')}
                if 'attempt_token' not in cost_columns:
                    c.execute('ALTER TABLE analysis_costs ADD COLUMN attempt_token INTEGER')
                c.execute('CREATE UNIQUE INDEX IF NOT EXISTS cost_attempt ON analysis_costs(job_id, attempt_token)')
                if 'last_failure_json' not in columns:
                    c.execute('ALTER TABLE analysis_jobs ADD COLUMN last_failure_json TEXT')
                alert_columns = {r['name'] for r in c.execute('PRAGMA table_info(alerts)')}
                if 'group_id' not in alert_columns:
                    c.execute('ALTER TABLE alerts ADD COLUMN group_id TEXT')
                c.execute('CREATE INDEX IF NOT EXISTS alerts_group ON alerts (group_id)')
                self._backfill_groups(c, datetime.now(timezone.utc))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _tx(self):
        store = self

        class _T:
            def __enter__(self_inner):
                store._lock.acquire()
                store._conn.execute('BEGIN IMMEDIATE')
                return store._conn

            def __exit__(self_inner, exc_type, *_):
                try:
                    store._conn.execute('ROLLBACK' if exc_type else 'COMMIT')
                finally:
                    store._lock.release()
        return _T()

    # ------------------------------------------------------------------ chuyển dữ liệu cũ (theo cảnh báo) sang nhóm

    def _backfill_groups(self, c: sqlite3.Connection, now: datetime) -> None:
        """Cảnh báo chưa thuộc nhóm (dữ liệu trước khi gộp) → gán nhóm. Không xóa dữ liệu nào:
        - group_id = alert_id của cảnh báo đại diện (ưu tiên còn mở, có kết quả phân tích, mới nhất) → job / dependency /
          chi phí của cảnh báo đó trỏ thẳng vào nhóm; kết quả phân tích của nó được chép sang nhóm.
        - Nhóm một rủi ro: fingerprint nhóm = fingerprint cảnh báo → kết quả READY và dependency còn hiệu lực.
          Nhóm nhiều rủi ro: kết quả cũ chỉ phủ một rủi ro → STALE và (nếu bật tự động) xếp một lượt phân tích tổng hợp.
        - Job còn chờ của cảnh báo không phải đại diện → SUPERSEDED (giữ dòng).
        - Đã đọc / đã ẩn theo cảnh báo → theo nhóm (ẩn giữ ảnh chụp các rủi ro đã ẩn; rủi ro chưa ẩn làm nhóm hiện)."""
        rows = c.execute('SELECT * FROM alerts WHERE group_id IS NULL ORDER BY created_at').fetchall()
        buckets: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
        for r in rows:
            buckets.setdefault((r['workspace'], r['project_id'], group_key(r['rule'], r['subject_id'])), []).append(r)
        for (ws, pid, key), members in buckets.items():
            found = c.execute('SELECT group_id FROM alert_groups WHERE workspace=? AND project_id=? AND group_key=?',
                              (ws, pid, key)).fetchone()
            if found is not None:
                gid = found['group_id']
            else:
                anchor = max(members, key=lambda r: (r['status'] == 'OPEN', r['analysis_json'] is not None,
                                                     r['updated_at']))
                gid = anchor['alert_id']
                c.execute('INSERT INTO alert_groups (group_id, workspace, project_id, group_key, subject_id, status, '
                          'severity, title, fingerprint, risks_json, eligible_at, analysis_status, analysis_json, '
                          'analysis_fingerprint, created_at, updated_at, resolved_at) '
                          "VALUES (?,?,?,?,?,?,?,?,?,'{}',NULL,?,?,?,?,?,?)",
                          (gid, ws, pid, key, anchor['subject_id'], anchor['status'], anchor['severity'],
                           anchor['title'], anchor['fingerprint'], anchor['analysis_status'], anchor['analysis_json'],
                           anchor['analysis_fingerprint'], anchor['created_at'], anchor['updated_at'],
                           anchor['resolved_at']))
            ids = [m['alert_id'] for m in members]
            marks = ','.join('?' * len(ids))
            c.execute(f'UPDATE alerts SET group_id=? WHERE alert_id IN ({marks})', (gid, *ids))
            manual = c.execute(
                "SELECT 1 FROM analysis_jobs j JOIN alerts a ON a.alert_id=j.alert_id "
                "WHERE a.group_id=? AND a.status='OPEN' AND j.fingerprint=a.fingerprint "
                f"AND j.manual=1 AND j.state IN {_ACTIVE} LIMIT 1", (gid,)
            ).fetchone() is not None
            others = [i for i in ids if i != gid]
            if others:
                c.execute(f"UPDATE analysis_jobs SET state='SUPERSEDED' WHERE state IN {_ACTIVE} AND alert_id IN "
                          f"({','.join('?' * len(others))})", others)
            self._migrate_user_state(c, gid, members)
            self._refresh_group(c, gid, now, manual=manual)

    @staticmethod
    def _migrate_user_state(c: sqlite3.Connection, gid: str, members: list[sqlite3.Row]) -> None:
        by_id = {m['alert_id']: m for m in members}
        marks = ','.join('?' * len(by_id))
        states: dict[str, list[sqlite3.Row]] = {}
        for s in c.execute(f'SELECT * FROM alert_user_state WHERE alert_id IN ({marks})', list(by_id)):
            states.setdefault(s['member_id'], []).append(s)
        open_ids = {m['alert_id'] for m in members if m['status'] == 'OPEN'} or set(by_id)
        for member_id, rows in states.items():
            read = {s['alert_id']: s['read_at'] for s in rows if s['read_at']}
            read_at = max(read.values()) if open_ids <= set(read) else None
            hidden = [s for s in rows if s['dismissed_at']]
            snap = {by_id[s['alert_id']]['rule']: {'severity': by_id[s['alert_id']]['severity'],
                                                   'since': by_id[s['alert_id']]['created_at']} for s in hidden}
            c.execute('INSERT OR IGNORE INTO group_user_state (group_id, member_id, read_at, dismissed_at, '
                      'dismissed_risks_json) VALUES (?,?,?,?,?)',
                      (gid, member_id, read_at, max(s['dismissed_at'] for s in hidden) if hidden else None,
                       json.dumps(snap, sort_keys=True) if hidden else None))

    # ------------------------------------------------------------------ findings → alerts → nhóm (+ P06)

    def upsert_findings(self, workspace: str, project_id: str, snapshot_id: str, findings: Iterable[Finding],
                        now: datetime, *, unknown: Iterable[tuple[str, str]] = ()) -> dict[str, int]:
        """Snapshot ĐẦY ĐỦ của project → cập nhật từng rủi ro rồi từng nhóm. Trả số đếm THEO RỦI RO
        {new, changed, unchanged, resolved}.

        WI-01: (rule, subject) trong `unknown` = detector chưa đủ dữ liệu → rủi ro OPEN giữ nguyên (không resolve).
        Chỉ resolve khi NO_MATCH đã xác minh hoặc đối tượng không còn trong snapshot. Nhóm được đánh giá lại SAU khi mọi
        rủi ro của snapshot đã cập nhật → một snapshot đổi nhiều rủi ro của cùng Work Item chỉ tạo MỘT job."""
        stats = {'new': 0, 'changed': 0, 'unchanged': 0, 'resolved': 0}
        seen: set[tuple[str, str]] = set(unknown)
        created: set[str] = set()
        with self._tx() as c:
            for f in findings:
                seen.add((f.rule, f.subject_id))
                row = c.execute('SELECT * FROM alerts WHERE workspace=? AND project_id=? AND rule=? AND subject_id=?',
                                (workspace, project_id, f.rule, f.subject_id)).fetchone()
                ev = json.dumps({'evidence': f.evidence, 'refs': list(f.evidence_refs)}, ensure_ascii=False,
                                default=str)
                if row is None:
                    aid = uuid.uuid4().hex
                    gid, new_group = self._group_for(c, workspace, project_id, f, aid, now)
                    if new_group:
                        created.add(gid)
                    c.execute('INSERT INTO alerts (alert_id, workspace, project_id, rule, subject_id, severity, title, '
                              'fingerprint, snapshot_id, evidence_json, status, analysis_status, analysis_json, '
                              'analysis_fingerprint, created_at, updated_at, resolved_at, group_id) '
                              "VALUES (?,?,?,?,?,?,?,?,?,?,'OPEN','PENDING',NULL,NULL,?,?,NULL,?)",
                              (aid, workspace, project_id, f.rule, f.subject_id, f.severity, f.title, f.fingerprint,
                               snapshot_id, ev, _iso(now), _iso(now), gid))
                    stats['new'] += 1
                elif row['fingerprint'] == f.fingerprint and row['status'] == 'OPEN':
                    c.execute('UPDATE alerts SET snapshot_id=? WHERE alert_id=?', (snapshot_id, row['alert_id']))
                    stats['unchanged'] += 1
                else:   # dữ liệu nghiệp vụ của rủi ro đổi (hoặc điều kiện quay lại)
                    reopened = row['status'] == 'RESOLVED'
                    c.execute("UPDATE alerts SET fingerprint=?, severity=?, title=?, snapshot_id=?, evidence_json=?, "
                              "status='OPEN', resolved_at=NULL, updated_at=?, created_at=CASE WHEN ? THEN ? ELSE "
                              "created_at END WHERE alert_id=?",
                              (f.fingerprint, f.severity, f.title, snapshot_id, ev, _iso(now), int(reopened),
                               _iso(now), row['alert_id']))
                    stats['changed'] += 1
            open_rows = c.execute("SELECT alert_id, group_id, rule, subject_id FROM alerts WHERE workspace=? "
                                  "AND project_id=? AND status='OPEN'", (workspace, project_id)).fetchall()
            for row in open_rows:
                if (row['rule'], row['subject_id']) not in seen:
                    c.execute("UPDATE alerts SET status='RESOLVED', resolved_at=?, updated_at=? WHERE alert_id=?",
                              (_iso(now), _iso(now), row['alert_id']))
                    stats['resolved'] += 1
            # Includes reopened groups and those whose last risk was just resolved.
            for gid in dict.fromkeys(row['group_id'] for row in open_rows):
                self._refresh_group(c, gid, now, new=gid in created)
        return stats

    @staticmethod
    def _group_for(c: sqlite3.Connection, workspace: str, project_id: str, f: Finding, alert_id: str,
                   now: datetime) -> tuple[str, bool]:
        """Nhóm của rủi ro (tạo mới với group_id = alert_id của rủi ro đầu tiên). → (group_id, mới tạo?)."""
        key = group_key(f.rule, f.subject_id)
        row = c.execute('SELECT group_id FROM alert_groups WHERE workspace=? AND project_id=? AND group_key=?',
                        (workspace, project_id, key)).fetchone()
        if row is not None:
            return row['group_id'], False
        c.execute('INSERT INTO alert_groups (group_id, workspace, project_id, group_key, subject_id, status, severity, '
                  'title, fingerprint, risks_json, eligible_at, analysis_status, analysis_json, analysis_fingerprint, '
                  "created_at, updated_at, resolved_at) VALUES (?,?,?,?,?,'OPEN',?,?,'','{}',NULL,'PENDING',NULL,"
                  'NULL,?,?,NULL)',
                  (alert_id, workspace, project_id, key, f.subject_id, f.severity, f.title, _iso(now), _iso(now)))
        return alert_id, True

    @staticmethod
    def _eligible_at(members: list[sqlite3.Row]) -> str | None:
        """Thời điểm sớm nhất nhóm cần phân tích AI (quy tắc sẵn có, áp dụng theo từng rủi ro): P01 chỉ khi đã quá hạn;
        P02 sau thời gian chờ 24h kể từ lúc rủi ro xuất hiện; rủi ro khác ngay. None = không rủi ro nào cần AI."""
        times = []
        for m in members:
            ev = _loads(m['evidence_json'], {}).get('evidence') or {}
            since = datetime.fromisoformat(m['created_at'])
            if m['rule'] == 'P01' and ev.get('overdue') is not True:
                continue
            times.append(since + timedelta(seconds=P02_GRACE_S) if m['rule'] == 'P02' else since)
        return _iso(min(times)) if times else None

    def _refresh_group(self, c: sqlite3.Connection, gid: str, now: datetime, *, new: bool = False,
                       manual: bool = False) -> str:
        """Đánh giá lại MỘT nhóm từ các rủi ro đang mở của nó. → new | changed | unchanged | resolved | none."""
        g = c.execute('SELECT * FROM alert_groups WHERE group_id=?', (gid,)).fetchone()
        if g is None:
            return 'none'
        members = c.execute("SELECT * FROM alerts WHERE group_id=? AND status='OPEN'", (gid,)).fetchall()
        if not members:
            if g['status'] != 'OPEN':
                return 'none'
            c.execute("UPDATE alert_groups SET status='RESOLVED', resolved_at=?, updated_at=?, risks_json='{}' "
                      'WHERE group_id=?', (_iso(now), _iso(now), gid))
            c.execute(f"UPDATE analysis_jobs SET state='SUPERSEDED' WHERE alert_id=? AND state IN {_ACTIVE}", (gid,))
            return 'resolved'
        ordered = sorted(members, key=lambda m: (_rank(m['severity']), m['rule']))
        risks = {m['rule']: {'alert_id': m['alert_id'], 'fingerprint': m['fingerprint'], 'severity': m['severity'],
                             'since': m['created_at']} for m in ordered}
        fp = group_fingerprint({rule: r['fingerprint'] for rule, r in risks.items()})
        shared = (ordered[0]['severity'], ordered[0]['title'], json.dumps(risks, sort_keys=True),
                  self._eligible_at(ordered))
        reopened = g['status'] != 'OPEN'
        if not new and not reopened and fp == g['fingerprint']:
            c.execute('UPDATE alert_groups SET severity=?, title=?, risks_json=?, eligible_at=? WHERE group_id=?',
                      (*shared, gid))
            if self.auto_analyze and self._missed_while_paused(c, gid):
                self._enqueue(c, gid, fp, now)   # bật lại: nhóm phát sinh / đổi lúc tắt tự động
            return 'unchanged'
        # P06: một rủi ro đổi / thêm / hết (hoặc nhóm mở lại) → đánh giá lại cả nhóm
        c.execute("UPDATE alert_groups SET severity=?, title=?, risks_json=?, eligible_at=?, fingerprint=?, "
                  "status='OPEN', resolved_at=NULL, updated_at=?, created_at=CASE WHEN ? THEN ? ELSE created_at END, "
                  "analysis_status=CASE WHEN analysis_json IS NULL THEN 'PENDING' ELSE 'STALE' END WHERE group_id=?",
                  (*shared, fp, _iso(now), int(reopened), _iso(now), gid))
        c.execute(f"UPDATE analysis_jobs SET state='SUPERSEDED' WHERE alert_id=? AND fingerprint<>? AND state IN "
                  f"{_ACTIVE}", (gid, fp))
        self._enqueue(c, gid, fp, now, manual=manual)
        return 'new' if new else 'changed'

    @staticmethod
    def _missed_while_paused(c: sqlite3.Connection, gid: str) -> bool:
        """Nhóm cần phân tích nhưng KHÔNG có job cho fingerprint hiện tại — chỉ xảy ra khi nó phát sinh / đổi / bị
        P06 đánh STALE (CHANGED) lúc phân tích tự động đang tắt. Không đụng: đã có job (kể cả FAILED/SUCCEEDED đã chạy),
        STALE do dữ liệu UNKNOWN (P06 giữ theo dõi, không enqueue)."""
        g = c.execute('SELECT analysis_status, fingerprint FROM alert_groups WHERE group_id=?', (gid,)).fetchone()
        if g is None or g['analysis_status'] not in ('PENDING', 'STALE'):
            return False
        if c.execute(f"SELECT 1 FROM analysis_jobs WHERE alert_id=? AND fingerprint=? AND state IN {_ACTIVE}",
                     (gid, g['fingerprint'])).fetchone():
            return False
        if g['analysis_status'] == 'PENDING':
            return c.execute('SELECT 1 FROM analysis_jobs WHERE alert_id=? AND fingerprint=?',
                             (gid, g['fingerprint'])).fetchone() is None
        unknown = c.execute('SELECT 1 FROM analysis_dependencies WHERE alert_id=? AND fingerprint=? AND unknown=1',
                            (gid, g['fingerprint'])).fetchone()
        return unknown is None

    def _enqueue(self, c: sqlite3.Connection, gid: str, fp: str, now: datetime, *, manual: bool = False,
                 keep_flag: bool = False) -> None:
        """manual=True: bỏ qua công tắc tự động (job người dùng yêu cầu / job đang chạy được xếp lại).
        Cờ manual của job = manual, trừ keep_flag=True (requeue) giữ nguyên cờ cũ của dòng job."""
        g = c.execute('SELECT eligible_at FROM alert_groups WHERE group_id=?', (gid,)).fetchone()
        if g is None:
            return
        if g['eligible_at'] is None:     # không rủi ro nào cần AI (vd. chỉ P01 sắp đến hạn) → chỉ tín hiệu detector
            c.execute("UPDATE alert_groups SET analysis_status='SKIPPED', analysis_json=NULL, analysis_fingerprint=NULL "
                      'WHERE group_id=?', (gid,))
            c.execute(f"UPDATE analysis_jobs SET state='SUPERSEDED' WHERE alert_id=? AND state IN {_ACTIVE}", (gid,))
            return
        if not (self.auto_analyze or manual):
            return      # tắt phân tích tự động: nhóm giữ PENDING/STALE, không có job — chờ người dùng yêu cầu
        last = c.execute('SELECT MAX(COALESCE(last_analysis_started_at, created_at)) AS t FROM analysis_jobs '
                         'WHERE alert_id=?', (gid,)).fetchone()['t']
        start = max(now, datetime.fromisoformat(g['eligible_at']))
        if last:
            start = max(start, datetime.fromisoformat(last) + timedelta(seconds=COOLDOWN_S))   # cooldown 30 phút
        flag_sql = 'analysis_jobs.manual' if keep_flag else 'excluded.manual'
        c.execute(
            "INSERT INTO analysis_jobs "
            "(job_id, alert_id, fingerprint, state, next_attempt_at, created_at, manual) "
            "VALUES (?,?,?,'QUEUED',?,?,?) "
            "ON CONFLICT(alert_id, fingerprint) DO UPDATE SET "
            "state='QUEUED', attempts=0, "
            "next_attempt_at=excluded.next_attempt_at, "
            "created_at=excluded.created_at, "
            "lease_until=NULL, safe_error_code=NULL, "
            f"manual={flag_sql}, "
            "fencing_token=analysis_jobs.fencing_token+1",
            (uuid.uuid4().hex, gid, fp, _iso(start), _iso(now), int(manual and not keep_flag))
        )

    # ------------------------------------------------------------------ jobs

    def auto_spend_usd(self, now: datetime, c: sqlite3.Connection | None = None) -> float:
        """Tổng chi phí ƯỚC TÍNH của job tự động trong cửa sổ budget_window_s gần nhất."""
        since = _iso(now - timedelta(seconds=self.budget_window_s))
        q = 'SELECT COALESCE(SUM(est_cost_usd), 0) FROM analysis_costs WHERE manual=0 AND recorded_at>=?'
        if c is not None:
            return float(c.execute(q, (since,)).fetchone()[0])
        with self._lock:
            return float(self._conn.execute(q, (since,)).fetchone()[0])

    def auto_budget_reached(self, now: datetime, c: sqlite3.Connection | None = None) -> bool:
        if self.auto_budget_usd is None:
            return False
        if c is None:
            with self._lock:
                return self.auto_budget_reached(now, self._conn)
        since = _iso(now - timedelta(seconds=self.budget_window_s))
        incomplete = c.execute('SELECT 1 FROM analysis_costs WHERE manual=0 AND cost_complete=0 '
                               'AND recorded_at>=? LIMIT 1', (since,)).fetchone()
        return bool(incomplete) or self.auto_spend_usd(now, c) >= self.auto_budget_usd

    def record_cost(self, job: dict[str, Any], outcome: str, usage: dict[str, Any] | None, now: datetime) -> None:
        """Ghi chi phí ƯỚC TÍNH của một lần chạy job (kể cả thất bại / hoãn / bị thay thế)."""
        usage = usage or {}
        with self._tx() as c:
            c.execute('INSERT INTO analysis_costs VALUES (?,?,?,?,?,?,?,?,?,?) '
                      'ON CONFLICT(job_id,attempt_token) DO UPDATE SET recorded_at=excluded.recorded_at, '
                      'outcome=excluded.outcome, est_cost_usd=excluded.est_cost_usd, cost_complete=excluded.cost_complete, '
                      'usage_json=excluded.usage_json, trace_id=excluded.trace_id',
                      (job['job_id'], job['alert_id'], _iso(now), int(bool(job.get('manual'))), outcome,
                       usage.get('est_cost_total_usd'), int(bool(usage.get('cost_complete'))),
                       json.dumps(usage, ensure_ascii=False, default=str), usage.get('trace_id'), job['fencing_token']))

    def costs(self, *, since: datetime | None = None) -> list[dict[str, Any]]:
        q = 'SELECT * FROM analysis_costs' + (' WHERE recorded_at>=?' if since else '') + ' ORDER BY recorded_at'
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, (_iso(since),) if since else ())]

    def claim_job(self, now: datetime, *, lease_s: float = JOB_LEASE_S) -> dict[str, Any] | None:
        """Một job tới hạn (QUEUED/RETRY_WAIT hoặc RUNNING đã hết lease) của một nhóm còn mở, đúng fingerprint hiện
        hành và đã tới lúc cần AI (eligible_at). Chỉ 1 job RUNNING còn lease tại một thời điểm.
        Tắt tự động HOẶC chạm giới hạn chi phí job tự động → chỉ nhận job người dùng yêu cầu (manual=1).
        job['alert_id'] = job['group_id'] = nhóm được phân tích."""
        with self._tx() as c:
            manual_only = not self.auto_analyze or self.auto_budget_reached(now, c)
            busy = c.execute("SELECT 1 FROM analysis_jobs WHERE state='RUNNING' AND lease_until>?",
                             (_iso(now),)).fetchone()
            if busy:
                return None
            exhausted = c.execute(
                "SELECT job_id, alert_id, fingerprint FROM analysis_jobs "
                "WHERE state='RUNNING' AND lease_until<=? AND attempts>=?",
                (_iso(now), MAX_ATTEMPTS)
            ).fetchall()

            for job in exhausted:
                c.execute(
                    "UPDATE analysis_jobs SET state='FAILED', "
                    "lease_until=NULL, safe_error_code='LEASE_EXPIRED' "
                    "WHERE job_id=?",
                    (job['job_id'],)
                )
                c.execute(
                    "UPDATE alert_groups SET analysis_status='FAILED', updated_at=? "
                    "WHERE group_id=? AND fingerprint=? AND status='OPEN'",
                    (_iso(now), job['alert_id'], job['fingerprint'])
                )

            row = c.execute(
                "SELECT j.* FROM analysis_jobs j JOIN alert_groups g ON g.group_id=j.alert_id WHERE g.status='OPEN' "
                "AND g.fingerprint=j.fingerprint AND g.eligible_at IS NOT NULL AND "
                "julianday(g.eligible_at)<=julianday(?) AND "
                + ("j.manual=1 AND " if manual_only else "") +   # tắt tự động / hết ngân sách: chỉ job người dùng
                "j.attempts<? AND ((j.state IN ('QUEUED','RETRY_WAIT') AND j.next_attempt_at<=?) OR "
                "(j.state='RUNNING' AND j.lease_until<=?)) ORDER BY CASE g.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' "
                "THEN 1 ELSE 2 END, j.created_at LIMIT 1", (_iso(now), MAX_ATTEMPTS, _iso(now), _iso(now))).fetchone()
            if row is None:
                return None
            token = row['fencing_token'] + 1
            c.execute("UPDATE analysis_jobs SET state='RUNNING', attempts=attempts+1, lease_until=?, fencing_token=?, last_analysis_started_at=? "
                      'WHERE job_id=?', (_iso(now + timedelta(seconds=lease_s)),
                                         token, _iso(now), row['job_id']))
            if self.auto_budget_usd is not None:
                # A crash or another worker claiming between completion and accounting cannot bypass admission.
                c.execute('INSERT INTO analysis_costs (job_id,alert_id,recorded_at,manual,outcome,attempt_token) '
                          'VALUES (?,?,?,?,?,?)', (row['job_id'], row['alert_id'], _iso(now), row['manual'], 'RUNNING', token))
            out = dict(row)
            out.update(fencing_token=token, attempts=row['attempts'] + 1, state='RUNNING', group_id=row['alert_id'])
            return out

    def complete_job(self, job: dict[str, Any], result: dict[str, Any], now: datetime, *,
                     dependencies: dict[str, Any] | None = None) -> bool:
        """Ghi kết quả chỉ khi job vẫn RUNNING đúng token VÀ nhóm còn đúng fingerprint (không ghi đè kết quả mới).

        WI-03.2: dependencies = {'digests': {...}, 'generation_id': ...} của kết quả READY → lưu cùng transaction;
        kết quả khác READY hoặc không có dependencies → xóa dependency cũ (không theo dõi căn cứ đã hết hiệu lực)."""
        with self._tx() as c:
            cur = c.execute("UPDATE analysis_jobs SET state='SUCCEEDED', lease_until=NULL WHERE job_id=? AND "
                            "state='RUNNING' AND fencing_token=? AND lease_until>?",
                            (job['job_id'], job['fencing_token'], _iso(now)))
            if cur.rowcount != 1:
                return False
            group = c.execute('SELECT fingerprint, status FROM alert_groups WHERE group_id=?',
                              (job['alert_id'],)).fetchone()
            if (group is None or group['status'] != 'OPEN'
                    or group['fingerprint'] != job['fingerprint']):
                c.execute("UPDATE analysis_jobs SET state='SUPERSEDED' WHERE job_id=?", (job['job_id'],))
                return False
            status = 'READY' if result.get('status') == 'READY' else ('SKIPPED' if result.get('status') == 'SKIPPED'
                                                                       else 'FAILED')
            c.execute('UPDATE alert_groups SET analysis_status=?, analysis_json=?, analysis_fingerprint=?, updated_at=? '
                      'WHERE group_id=?', (status, json.dumps(result, ensure_ascii=False, default=str),
                                           job['fingerprint'], _iso(now), job['alert_id']))
            c.execute('DELETE FROM analysis_dependencies WHERE alert_id=?', (job['alert_id'],))
            if status == 'READY' and dependencies:
                c.execute('INSERT INTO analysis_dependencies VALUES (?,?,?,0,?,?)',
                          (job['alert_id'], job['fingerprint'], json.dumps(dependencies['digests'], sort_keys=True),
                           dependencies.get('generation_id'), _iso(now)))
            return True

    def defer_for_interaction(self, job: dict[str, Any], now: datetime) -> None:
        with self._tx() as c:
            c.execute("UPDATE analysis_jobs SET state='QUEUED', lease_until=NULL, attempts=attempts-1, "
                      "safe_error_code='INTERACTIVE_PRIORITY', fencing_token=fencing_token+1, next_attempt_at=? WHERE job_id=? AND state='RUNNING' "
                      "AND fencing_token=? AND lease_until>?", (_iso(now), job['job_id'], job['fencing_token'], _iso(now)))

    def requeue_job(self, job: dict[str, Any], now: datetime) -> bool:
        """Job đang chạy nhưng căn cứ đã đổi trong lúc chạy → KHÔNG ghi kết quả; đưa lại hàng đợi (cùng dòng job,
        fencing tăng, cooldown/grace như _enqueue). False = job không còn là của mình (token/lease/fingerprint)."""
        with self._tx() as c:
            row = c.execute("SELECT 1 FROM analysis_jobs j JOIN alert_groups g ON g.group_id=j.alert_id WHERE "
                            "j.job_id=? AND j.state='RUNNING' AND j.fencing_token=? AND j.lease_until>? AND "
                            "g.status='OPEN' AND g.fingerprint=j.fingerprint",
                            (job['job_id'], job['fencing_token'], _iso(now))).fetchone()
            if row is None:
                return False
            c.execute("UPDATE alert_groups SET analysis_status=CASE WHEN analysis_json IS NULL THEN 'PENDING' ELSE "
                      "'STALE' END, updated_at=? WHERE group_id=?", (_iso(now), job['alert_id']))
            self._enqueue(c, job['alert_id'], job['fingerprint'], now, manual=True, keep_flag=True)
            return True

    # ------------------------------------------------------------------ WI-03.2 dependency (Adaptive P06)

    def dependency_watch(self, workspace: str, project_id: str) -> list[dict[str, Any]]:
        """Nhóm OPEN có kết quả đang được theo dõi: READY, hoặc STALE vì dữ liệu UNKNOWN. Dependency gắn fingerprint
        cũ (P06 fingerprint đã đổi) bị bỏ qua — nhánh upsert_findings đã xử lý."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT d.*, g.analysis_status FROM analysis_dependencies d JOIN alert_groups g ON "
                "g.group_id=d.alert_id WHERE g.workspace=? AND g.project_id=? AND g.status='OPEN' AND "
                "g.fingerprint=d.fingerprint AND (g.analysis_status='READY' OR (g.analysis_status='STALE' AND "
                "d.unknown=1))", (workspace, project_id)).fetchall()
        return [{**dict(r), 'digests': json.loads(r['digests_json'])} for r in rows]

    def apply_dependency_check(self, watched: dict[str, Any], outcome: str, now: datetime) -> bool:
        """outcome: CHANGED → STALE + enqueue (cooldown) và bỏ theo dõi; UNKNOWN → STALE, giữ theo dõi; SAME khi đang
        UNKNOWN → READY lại (căn cứ y hệt). Compare-and-set trên bản đã đọc: kết quả mới ghi xen giữa không bị đè."""
        with self._tx() as c:
            cur = c.execute("SELECT 1 FROM analysis_dependencies d JOIN alert_groups g ON g.group_id=d.alert_id WHERE "
                            "d.alert_id=? AND d.digests_json=? AND d.unknown=? AND d.fingerprint=? AND "
                            "g.fingerprint=d.fingerprint AND g.status='OPEN' AND g.analysis_status=?",
                            (watched['alert_id'], watched['digests_json'], watched['unknown'], watched['fingerprint'],
                             watched['analysis_status'])).fetchone()
            if cur is None:
                return False
            gid = watched['alert_id']
            if outcome == 'CHANGED':
                c.execute("UPDATE alert_groups SET analysis_status='STALE', updated_at=? WHERE group_id=?",
                          (_iso(now), gid))
                c.execute('DELETE FROM analysis_dependencies WHERE alert_id=?', (gid,))
                self._enqueue(c, gid, watched['fingerprint'], now)
            elif outcome == 'UNKNOWN':
                c.execute("UPDATE alert_groups SET analysis_status='STALE', updated_at=? WHERE group_id=?",
                          (_iso(now), gid))
                c.execute('UPDATE analysis_dependencies SET unknown=1, updated_at=? WHERE alert_id=?', (_iso(now), gid))
            elif outcome == 'SAME' and watched['unknown']:
                c.execute("UPDATE alert_groups SET analysis_status='READY', updated_at=? WHERE group_id=?",
                          (_iso(now), gid))
                c.execute('UPDATE analysis_dependencies SET unknown=0, updated_at=? WHERE alert_id=?', (_iso(now), gid))
            else:
                return False
            return True

    def dependencies(self, alert_or_group_id: str) -> dict[str, Any] | None:
        with self._lock:
            gid = self._resolve(self._conn, alert_or_group_id)
            row = self._conn.execute('SELECT * FROM analysis_dependencies WHERE alert_id=?', (gid,)).fetchone()
        return {**dict(row), 'digests': json.loads(row['digests_json'])} if row else None

    def fail_job(self, job: dict[str, Any], code: str, now: datetime, *, retry_after_s: float = 60.0,
                 detail: dict[str, Any] | None = None, retry: bool = True) -> str:
        """detail: nguyên nhân AN TOÀN để chẩn đoán (stop_reason, llm_failure, answer_limitations, grounding_errors).
        retry=False: lỗi không tạm thời (chạy lại cho cùng kết quả) → FAILED ngay, không tốn thêm một lần phân tích."""
        with self._tx() as c:
            final = job['attempts'] >= MAX_ATTEMPTS or not retry
            state = 'FAILED' if final else 'RETRY_WAIT'
            if detail:
                c.execute('UPDATE analysis_jobs SET last_failure_json=? WHERE job_id=? AND fencing_token=?',
                          (json.dumps(detail, ensure_ascii=False, default=str)[:4000], job['job_id'],
                           job['fencing_token']))
            cur = c.execute('UPDATE analysis_jobs SET state=?, safe_error_code=?, next_attempt_at=?, lease_until=NULL '
                            "WHERE job_id=? AND state='RUNNING' AND fencing_token=? "
                            "AND lease_until>? AND EXISTS "
                            "(SELECT 1 FROM alert_groups g WHERE "
                            "g.group_id=analysis_jobs.alert_id "
                            "AND g.status='OPEN' "
                            "AND g.fingerprint=analysis_jobs.fingerprint)",
                            (state, code[:60], _iso(now + timedelta(seconds=retry_after_s)), job['job_id'],
                             job['fencing_token'], _iso(now)))
            if cur.rowcount == 1 and final:
                c.execute("UPDATE alert_groups SET analysis_status='FAILED', updated_at=? WHERE group_id=? AND "
                          'fingerprint=?', (_iso(now), job['alert_id'], job['fingerprint']))
            return state if cur.rowcount == 1 else 'LOST'

    def request_reanalysis(self, alert_id: str, now: datetime, *, min_interval_s: float = MANUAL_REANALYSIS_MIN_S,
                           max_pending: int = MANUAL_REANALYSIS_MAX_PENDING) -> tuple[bool, str, datetime | None]:
        """Người dùng yêu cầu phân tích lại MỘT nhóm cảnh báo (alert_id = group_id hoặc id của một rủi ro trong nhóm).
        Có kiểm soát: nhóm còn OPEN và có rủi ro cần AI; không có job QUEUED/RETRY_WAIT/RUNNING; lần phân tích gần nhất
        cách ≥ min_interval_s; số job đang chờ toàn kho ≤ max_pending (tránh gọi LLM hàng loạt). Job đi qua
        ProactiveWorker như mọi job khác (nhường Agent tương tác, MAX_JOBS_PER_CYCLE).
        → (đã xếp hàng?, mã lý do, thời điểm sớm nhất được phép)."""
        with self._tx() as c:
            gid = self._resolve(c, alert_id)
            group = c.execute("SELECT status, fingerprint, eligible_at FROM alert_groups WHERE group_id=?",
                              (gid,)).fetchone() if gid else None
            if group is None or group['status'] != 'OPEN':
                return False, 'NOT_OPEN', None
            if group['eligible_at'] is None:
                return False, 'NOT_APPLICABLE', None      # không rủi ro nào cần AI (worker sẽ không nhận job)
            busy = c.execute(f"SELECT state, manual FROM analysis_jobs WHERE alert_id=? AND state IN {_ACTIVE}",
                             (gid,)).fetchone()
            # Tắt tự động: job TỰ ĐỘNG tồn đọng đang tạm dừng → người dùng được yêu cầu (chuyển thành job manual, cùng
            # dòng, không xóa). Job đang chạy / đã là manual / tự động đang bật → đã có trong hàng đợi.
            automatic = self.auto_analyze and not self.auto_budget_reached(now, c)
            if busy and (automatic or busy['state'] == 'RUNNING' or busy['manual']):
                return False, 'ALREADY_QUEUED', None
            # Đẩy job tự động đang tạm dừng (chưa từng chạy): chỉ tính các lần phân tích THỰC SỰ đã bắt đầu.
            last_sql = ('MAX(last_analysis_started_at)' if busy else
                        'MAX(COALESCE(last_analysis_started_at, created_at))')
            last = c.execute(f'SELECT {last_sql} AS t FROM analysis_jobs WHERE alert_id=?',
                             (gid,)).fetchone()['t']
            if last:
                earliest = datetime.fromisoformat(last) + timedelta(seconds=min_interval_s)
                if now < earliest:
                    return False, 'TOO_SOON', earliest
            pending = c.execute("SELECT COUNT(*) AS n FROM analysis_jobs WHERE state IN ('QUEUED','RETRY_WAIT')"
                                + ("" if automatic else " AND manual=1")).fetchone()['n']
            if pending >= max_pending:
                return False, 'QUEUE_FULL', None
            c.execute(
                "INSERT INTO analysis_jobs (job_id, alert_id, fingerprint, state, next_attempt_at, created_at) "
                "VALUES (?,?,?,'QUEUED',?,?) ON CONFLICT(alert_id, fingerprint) DO UPDATE SET state='QUEUED', "
                "attempts=0, next_attempt_at=excluded.next_attempt_at, created_at=excluded.created_at, "
                "lease_until=NULL, safe_error_code=NULL, manual=1, fencing_token=analysis_jobs.fencing_token+1",
                (uuid.uuid4().hex, gid, group['fingerprint'], _iso(now), _iso(now)))
            c.execute('UPDATE analysis_jobs SET manual=1 WHERE alert_id=? AND fingerprint=?',
                      (gid, group['fingerprint']))
            c.execute("UPDATE alert_groups SET analysis_status='PENDING' WHERE group_id=?", (gid,))
            return True, 'QUEUED', now

    def jobs(self, alert_or_group_id: str) -> list[dict[str, Any]]:
        """Job phân tích của NHÓM chứa id này (group_id hoặc id một rủi ro)."""
        with self._lock:
            gid = self._resolve(self._conn, alert_or_group_id)
            return [dict(r) for r in self._conn.execute('SELECT * FROM analysis_jobs WHERE alert_id=? ORDER BY '
                                                        'created_at', (gid,))]

    # ------------------------------------------------------------------ đọc + trạng thái user

    @staticmethod
    def _resolve(c: sqlite3.Connection, ref: str) -> str | None:
        """group_id của nhóm chứa `ref` (ref là group_id, hoặc alert_id của một rủi ro)."""
        if c.execute('SELECT 1 FROM alert_groups WHERE group_id=?', (ref,)).fetchone():
            return ref
        row = c.execute('SELECT group_id FROM alerts WHERE alert_id=?', (ref,)).fetchone()
        return row['group_id'] if row else None

    def group_id_of(self, alert_or_group_id: str) -> str | None:
        with self._lock:
            return self._resolve(self._conn, alert_or_group_id)

    def get(self, alert_id: str) -> dict[str, Any] | None:
        """Một RỦI RO (dòng alerts) + kết quả phân tích của nhóm chứa nó (analysis_status / analysis / group_id)."""
        with self._lock:
            row = self._conn.execute('SELECT * FROM alerts WHERE alert_id=?', (alert_id,)).fetchone()
            g = self._conn.execute('SELECT * FROM alert_groups WHERE group_id=?',
                                   (row['group_id'],)).fetchone() if row else None
        if row is None:
            return None
        out = _decode(dict(row))
        if g is not None:
            out.update(analysis_status=g['analysis_status'], analysis=_loads(g['analysis_json'], None),
                       analysis_fingerprint=g['analysis_fingerprint'], group_status=g['status'],
                       group_fingerprint=g['fingerprint'])
        return out

    def get_group(self, alert_or_group_id: str) -> dict[str, Any] | None:
        """Nhóm (đơn vị hiển thị/phân tích) kèm các rủi ro đang mở — xem _group_view."""
        with self._lock:
            gid = self._resolve(self._conn, alert_or_group_id)
            g = self._conn.execute('SELECT * FROM alert_groups WHERE group_id=?', (gid,)).fetchone() if gid else None
            if g is None:
                return None
            risks = self._conn.execute("SELECT * FROM alerts WHERE group_id=? AND status='OPEN'", (gid,)).fetchall()
        return _group_view(dict(g), [_decode(dict(r)) for r in risks])

    def list_groups(self, workspace: str, project_ids: Iterable[str], member_id: str, *, status: str = 'OPEN',
                    visibility: str = 'VISIBLE') -> list[dict[str, Any]]:
        """Nhóm cảnh báo trong phạm vi project_ids (đã kiểm quyền ở tầng gọi) + trạng thái đọc/ẩn của member.
        visibility: VISIBLE (không ẩn) | HIDDEN (đang ẩn) | ALL. Mỗi dòng có 'hidden'."""
        if visibility not in VISIBILITY:
            raise ValueError(f'visibility must be one of {VISIBILITY}')
        pids = sorted(set(project_ids))
        if not pids:
            return []
        marks = ','.join('?' * len(pids))
        with self._lock:
            groups = self._conn.execute(
                'SELECT g.*, u.read_at, u.dismissed_at, u.dismissed_risks_json FROM alert_groups g LEFT JOIN '
                f'group_user_state u ON u.group_id=g.group_id AND u.member_id=? WHERE g.workspace=? AND '
                f"g.project_id IN ({marks}) AND g.status=? ORDER BY CASE g.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' "
                "THEN 1 ELSE 2 END, g.updated_at DESC", (member_id, workspace, *pids, status)).fetchall()
            risks: dict[str, list[dict[str, Any]]] = {}
            for r in self._conn.execute(f"SELECT * FROM alerts WHERE workspace=? AND project_id IN ({marks}) AND "
                                        "status='OPEN'", (workspace, *pids)):
                risks.setdefault(r['group_id'], []).append(_decode(dict(r)))
        out = []
        for g in groups:
            g = dict(g)
            hidden = is_hidden(g.pop('dismissed_at'), _loads(g.pop('dismissed_risks_json'), {}),
                               _loads(g['risks_json'], {}))
            if (visibility == 'VISIBLE' and hidden) or (visibility == 'HIDDEN' and not hidden):
                continue
            read_at = g.pop('read_at')
            view = _group_view(g, risks.get(g['group_id'], []))
            view.update(read_at=read_at, hidden=hidden, dismissed_at=None)
            out.append(view)
        return out

    def list_alerts(self, workspace: str, project_ids: Iterable[str], member_id: str, *, status: str = 'OPEN',
                    rule: str | None = None, severity: str | None = None, include_dismissed: bool = False
                    ) -> list[dict[str, Any]]:
        """Từng RỦI RO (dòng alerts) kèm kết quả phân tích và trạng thái đọc/ẩn của NHÓM chứa nó."""
        pids = sorted(set(project_ids))
        if not pids:
            return []
        q = ('SELECT a.*, g.analysis_status AS g_status, g.analysis_json AS g_json, g.analysis_fingerprint AS g_fp, '
             'g.risks_json AS g_risks, u.read_at, u.dismissed_at, u.dismissed_risks_json FROM alerts a '
             'JOIN alert_groups g ON g.group_id=a.group_id LEFT JOIN group_user_state u ON u.group_id=a.group_id '
             f'AND u.member_id=? WHERE a.workspace=? AND a.project_id IN ({",".join("?" * len(pids))}) AND a.status=?')
        args: list[Any] = [member_id, workspace, *pids, status]
        if rule:
            q += ' AND a.rule=?'
            args.append(rule)
        if severity:
            q += ' AND a.severity=?'
            args.append(severity)
        q += " ORDER BY CASE a.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END, a.updated_at DESC"
        with self._lock:
            rows = [dict(r) for r in self._conn.execute(q, args)]
        out = []
        for r in rows:
            hidden = is_hidden(r['dismissed_at'], _loads(r.pop('dismissed_risks_json'), {}),
                               _loads(r.pop('g_risks'), {}))
            if hidden and not include_dismissed:
                continue
            r['dismissed_at'] = r['dismissed_at'] if hidden else None
            r['analysis_status'], r['analysis_fingerprint'] = r.pop('g_status'), r.pop('g_fp')
            r['analysis_json'] = r.pop('g_json')
            out.append(_decode(r))
        return out

    def mark(self, alert_id: str, member_id: str, now: datetime, *, dismiss: bool = False) -> None:
        """Đánh dấu đã đọc (dismiss=False) hoặc ẩn (dismiss=True) NHÓM chứa alert_id, chỉ cho member này."""
        if dismiss:
            self.set_hidden(alert_id, member_id, now, hidden=True)
            return
        with self._tx() as c:
            gid = self._resolve(c, alert_id)
            if gid is None:
                return
            c.execute('INSERT INTO group_user_state (group_id, member_id, read_at) VALUES (?,?,?) '
                      'ON CONFLICT(group_id, member_id) DO UPDATE SET read_at=excluded.read_at',
                      (gid, member_id, _iso(now)))

    def set_hidden(self, alert_id: str, member_id: str, now: datetime, *, hidden: bool) -> bool:
        """Ẩn / bỏ ẩn nhóm cho RIÊNG member (không đổi trạng thái rủi ro, không ảnh hưởng người khác). Ẩn lưu ảnh chụp
        rủi ro hiện tại (mức độ + lần xuất hiện) để nhóm tự hiện lại khi có rủi ro mới hoặc nặng hơn."""
        with self._tx() as c:
            gid = self._resolve(c, alert_id)
            g = c.execute('SELECT risks_json FROM alert_groups WHERE group_id=?', (gid,)).fetchone() if gid else None
            if g is None:
                return False
            snap = {rule: {'severity': r.get('severity'), 'since': r.get('since')}
                    for rule, r in _loads(g['risks_json'], {}).items()} if hidden else None
            c.execute('INSERT INTO group_user_state (group_id, member_id, dismissed_at, dismissed_risks_json) '
                      'VALUES (?,?,?,?) ON CONFLICT(group_id, member_id) DO UPDATE SET '
                      'dismissed_at=excluded.dismissed_at, dismissed_risks_json=excluded.dismissed_risks_json',
                      (gid, member_id, _iso(now) if hidden else None,
                       json.dumps(snap, sort_keys=True) if hidden else None))
            return True


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    row['evidence'] = _loads(row.pop('evidence_json', None), {})
    raw = row.pop('analysis_json', None)
    row['analysis'] = _loads(raw, None)
    return row


def _group_view(g: dict[str, Any], risks: list[dict[str, Any]]) -> dict[str, Any]:
    """Nhóm cho tầng trên: giữ các khóa quen thuộc của một cảnh báo (alert_id = group_id, rule / evidence / title của
    rủi ro chính — nặng nhất) để Agent nền, kiểm chứng và UI dùng chung; thêm `rules` và `risks` (detector + evidence
    RIÊNG của từng rủi ro, nặng nhất trước)."""
    risks = sorted(risks, key=lambda r: (_rank(r.get('severity')), r.get('rule')))
    g['analysis'] = _loads(g.pop('analysis_json', None), None)
    g.pop('risks_json', None)
    primary = risks[0] if risks else {}
    return {**g, 'alert_id': g['group_id'], 'rule': primary.get('rule') or g['group_key'].split(':', 1)[0],
            'rules': [r['rule'] for r in risks], 'evidence': primary.get('evidence') or {},
            'risks': [{k: r.get(k) for k in ('alert_id', 'rule', 'severity', 'title', 'fingerprint', 'evidence',
                                             'created_at', 'updated_at', 'snapshot_id')} for r in risks]}
