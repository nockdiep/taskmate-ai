"""Alert store (V3.2 §5, §8): alerts / analysis_jobs / alert_user_state + Adaptive P06.

- Unique (workspace, project, rule, subject) cho alert; unique (alert_id, fingerprint) cho job → chống trùng.
- P06 (adaptive): fingerprint đổi → alert OPEN với fingerprint mới, phân tích cũ STALE, job cũ SUPERSEDED, job mới
  (tôn trọng cooldown 30 phút). Fingerprint không đổi → không phân tích lại (không vòng gọi LLM liên tục).
- Snapshot ĐẦY ĐỦ không còn điều kiện → RESOLVED. Không bao giờ resolve từ dữ liệu thiếu (service chỉ gọi khi publish).
- Job: claim bằng transaction ngắn + lease + fencing; hoàn tất chỉ khi token và fingerprint còn khớp; tối đa 2 lần thử.
- Trạng thái đọc/ẩn theo từng user, không đổi trạng thái nghiệp vụ của alert.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from proactive.detectors import Finding

COOLDOWN_S = 1800.0
MANUAL_REANALYSIS_MIN_S = 600.0      # yêu cầu phân tích lại thủ công: tối thiểu 10 phút/cảnh báo
MANUAL_REANALYSIS_MAX_PENDING = 10   # tổng job đang chờ tối đa khi nhận yêu cầu thủ công
P02_GRACE_S = 86400.0
MAX_ATTEMPTS = 2
JOB_LEASE_S = 180.0   # ≥ thời gian tối đa một job nền (60s suy luận + 50s F03 + 40s chờ chat + dư) — chống chạy trùng

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project_id TEXT NOT NULL, rule TEXT NOT NULL,
    subject_id TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL, fingerprint TEXT NOT NULL,
    snapshot_id TEXT NOT NULL, evidence_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
    analysis_status TEXT NOT NULL CHECK (analysis_status IN ('PENDING','READY','FAILED','STALE','SKIPPED')),
    analysis_json TEXT, analysis_fingerprint TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    resolved_at TEXT, UNIQUE (workspace, project_id, rule, subject_id));
CREATE TABLE IF NOT EXISTS analysis_jobs (
    job_id TEXT PRIMARY KEY, alert_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('QUEUED','RUNNING','SUCCEEDED','RETRY_WAIT','FAILED','SUPERSEDED')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, lease_until TEXT, fencing_token INTEGER
    NOT NULL DEFAULT 0, safe_error_code TEXT, created_at TEXT NOT NULL, UNIQUE (alert_id, fingerprint));
CREATE TABLE IF NOT EXISTS alert_user_state (
    alert_id TEXT NOT NULL, member_id TEXT NOT NULL, read_at TEXT, dismissed_at TEXT,
    PRIMARY KEY (alert_id, member_id));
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
# WI-03.2: bảng riêng (không ALTER alerts — INSERT alerts dùng VALUES theo vị trí). DB cũ: CREATE IF NOT EXISTS.


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class AlertStore:
    def __init__(self, path: str | Path, *, auto_analyze: bool = True, auto_budget_usd: float | None = None,
                 budget_window_s: float = 86400.0):
        """auto_analyze=False (TASKMATE_PROACTIVE_AUTO_ANALYZE=0): Detector/Sync vẫn cập nhật alert và P06 vẫn đánh dấu
        STALE, nhưng KHÔNG tự xếp job phân tích AI (không tốn token khi khởi động/đồng bộ). Phân tích chỉ chạy khi người
        dùng yêu cầu từng cảnh báo (request_reanalysis — có giới hạn tần suất và hàng đợi)."""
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

    # ------------------------------------------------------------------ findings → alerts (+ P06)

    def upsert_findings(self, workspace: str, project_id: str, snapshot_id: str, findings: Iterable[Finding],
                        now: datetime, *, unknown: Iterable[tuple[str, str]] = ()) -> dict[str, int]:
        """Snapshot ĐẦY ĐỦ của project → cập nhật alert. Trả số đếm {new, changed, unchanged, resolved}.

        WI-01: (rule, subject) trong `unknown` = detector chưa đủ dữ liệu → alert OPEN giữ nguyên (không resolve).
        Chỉ resolve khi NO_MATCH đã xác minh hoặc đối tượng không còn trong snapshot."""
        stats = {'new': 0, 'changed': 0, 'unchanged': 0, 'resolved': 0}
        seen: set[tuple[str, str]] = set(unknown)
        with self._tx() as c:
            for f in findings:
                seen.add((f.rule, f.subject_id))
                row = c.execute('SELECT * FROM alerts WHERE workspace=? AND project_id=? AND rule=? AND subject_id=?',
                                (workspace, project_id, f.rule, f.subject_id)).fetchone()
                ev = json.dumps({'evidence': f.evidence, 'refs': list(f.evidence_refs)}, ensure_ascii=False,
                                default=str)
                if row is None:
                    aid = uuid.uuid4().hex
                    c.execute("INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,'OPEN','PENDING',NULL,NULL,?,?,NULL)",
                              (aid, workspace, project_id, f.rule, f.subject_id, f.severity, f.title, f.fingerprint,
                               snapshot_id, ev, _iso(now), _iso(now)))
                    self._enqueue(c, aid, f.fingerprint, now)
                    stats['new'] += 1
                elif row['fingerprint'] == f.fingerprint and row['status'] == 'OPEN':
                    c.execute('UPDATE alerts SET snapshot_id=? WHERE alert_id=?', (snapshot_id, row['alert_id']))
                    stats['unchanged'] += 1
                    if self.auto_analyze and self._missed_while_paused(c, row):
                        self._enqueue(c, row['alert_id'], f.fingerprint, now)   # bật lại: cảnh báo phát sinh lúc tắt
                else:   # P06: dữ liệu nghiệp vụ đổi (hoặc điều kiện quay lại) → đánh giá lại
                    aid = row['alert_id']
                    if row['status'] == 'RESOLVED':
                        c.execute(
                            "UPDATE alerts SET created_at=? WHERE alert_id=?",
                            (_iso(now), aid)
                        )
                    c.execute("UPDATE alerts SET fingerprint=?, severity=?, title=?, snapshot_id=?, evidence_json=?, "
                              "status='OPEN', resolved_at=NULL, updated_at=?, analysis_status=CASE WHEN analysis_json "
                              "IS NULL THEN 'PENDING' ELSE 'STALE' END WHERE alert_id=?",
                              (f.fingerprint, f.severity, f.title, snapshot_id, ev, _iso(now), aid))
                    c.execute("UPDATE analysis_jobs SET state='SUPERSEDED' WHERE alert_id=? AND fingerprint<>? AND "
                              "state IN ('QUEUED','RETRY_WAIT','RUNNING')", (aid, f.fingerprint))
                    self._enqueue(c, aid, f.fingerprint, now)
                    stats['changed'] += 1
            for row in c.execute("SELECT alert_id, rule, subject_id FROM alerts WHERE workspace=? AND project_id=? AND "
                                 "status='OPEN'", (workspace, project_id)).fetchall():
                if (row['rule'], row['subject_id']) not in seen:
                    c.execute("UPDATE alerts SET status='RESOLVED', resolved_at=?, updated_at=? WHERE alert_id=?",
                              (_iso(now), _iso(now), row['alert_id']))
                    c.execute("UPDATE analysis_jobs SET state='SUPERSEDED' WHERE alert_id=? AND state IN "
                              "('QUEUED','RETRY_WAIT','RUNNING')", (row['alert_id'],))
                    stats['resolved'] += 1
        return stats

    @staticmethod
    def _missed_while_paused(c: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Cảnh báo cần phân tích nhưng KHÔNG có job cho fingerprint hiện tại — chỉ xảy ra khi nó phát sinh / đổi / bị
        P06 đánh STALE (CHANGED) lúc phân tích tự động đang tắt. Không đụng: đã có job (kể cả FAILED/SUCCEEDED đã chạy),
        STALE do dữ liệu UNKNOWN (P06 giữ theo dõi, không enqueue)."""
        if row['analysis_status'] not in ('PENDING', 'STALE'):
            return False
        if c.execute("SELECT 1 FROM analysis_jobs WHERE alert_id=? AND fingerprint=? AND state IN "
                     "('QUEUED','RETRY_WAIT','RUNNING')", (row['alert_id'], row['fingerprint'])).fetchone():
            return False
        if row['analysis_status'] == 'PENDING':
            return c.execute('SELECT 1 FROM analysis_jobs WHERE alert_id=? AND fingerprint=?',
                             (row['alert_id'], row['fingerprint'])).fetchone() is None
        unknown = c.execute('SELECT 1 FROM analysis_dependencies WHERE alert_id=? AND fingerprint=? AND unknown=1',
                            (row['alert_id'], row['fingerprint'])).fetchone()
        return unknown is None

    def _enqueue(self, c: sqlite3.Connection, alert_id: str, fp: str, now: datetime, *, manual: bool = False,
                 keep_flag: bool = False) -> None:
        """manual=True: bỏ qua công tắc tự động (job người dùng yêu cầu / job đang chạy được xếp lại).
        Cờ manual của job = manual, trừ keep_flag=True (requeue) giữ nguyên cờ cũ của dòng job."""
        last = c.execute('SELECT MAX(COALESCE(last_analysis_started_at, created_at)) AS t FROM analysis_jobs WHERE alert_id=?', (alert_id,)).fetchone()['t']
        start = now
        alert = c.execute(
            "SELECT rule, created_at, evidence_json FROM alerts WHERE alert_id=?",
            (alert_id,)
        ).fetchone()
        if alert and alert['rule'] == 'P01':
            evidence = json.loads(alert['evidence_json']).get('evidence', {})
            if evidence.get('overdue') is not True:
                c.execute(
                    "UPDATE alerts SET analysis_status='SKIPPED', "
                    "analysis_json=NULL, analysis_fingerprint=NULL "
                    "WHERE alert_id=?",
                    (alert_id,)
                )
                c.execute(
                    "UPDATE analysis_jobs SET state='SUPERSEDED' "
                    "WHERE alert_id=? AND state IN "
                    "('QUEUED','RETRY_WAIT','RUNNING')",
                    (alert_id,)
                )
                return
        if not (self.auto_analyze or manual):
            return      # tắt phân tích tự động: alert giữ PENDING/STALE, không có job — chờ người dùng yêu cầu
        if alert and alert['rule'] == 'P02':
            start = max(
                start,
                datetime.fromisoformat(alert['created_at'])
                + timedelta(seconds=P02_GRACE_S)
            )
        if last:
            earliest = datetime.fromisoformat(last) + timedelta(seconds=COOLDOWN_S)
            start = max(start, earliest)                      # cooldown 30 phút giữa các lần phân tích cùng alert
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
            (uuid.uuid4().hex, alert_id, fp, _iso(start), _iso(now), int(manual and not keep_flag))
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
        """Một job tới hạn (QUEUED/RETRY_WAIT hoặc RUNNING đã hết lease). Chỉ 1 job RUNNING còn lease tại một thời điểm.
        Tắt tự động HOẶC chạm giới hạn chi phí job tự động → chỉ nhận job người dùng yêu cầu (manual=1)."""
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
                    "UPDATE alerts SET analysis_status='FAILED', updated_at=? "
                    "WHERE alert_id=? AND fingerprint=? AND status='OPEN'",
                    (_iso(now), job['alert_id'], job['fingerprint'])
                )

            row = c.execute(
                "SELECT j.* FROM analysis_jobs j JOIN alerts a ON a.alert_id=j.alert_id WHERE a.status='OPEN' AND "
                "a.fingerprint=j.fingerprint AND "
                "(a.rule<>'P01' OR CASE WHEN json_valid(a.evidence_json) "
                "THEN json_type(a.evidence_json, '$.evidence.overdue')='true' "
                "ELSE 0 END) AND "
                "(a.rule<>'P02' OR julianday(a.created_at)<=julianday(?)) AND "
                + ("j.manual=1 AND " if manual_only else "") +   # tắt tự động / hết ngân sách: chỉ job người dùng
                "j.attempts<? AND ((j.state IN ('QUEUED','RETRY_WAIT') AND j.next_attempt_at<=?) OR "
                "(j.state='RUNNING' AND j.lease_until<=?)) ORDER BY CASE a.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' "
                "THEN 1 ELSE 2 END, j.created_at LIMIT 1", (_iso(now - timedelta(seconds=P02_GRACE_S)),
                 MAX_ATTEMPTS, _iso(now), _iso(now))).fetchone()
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
            out.update(fencing_token=token, attempts=row['attempts'] + 1, state='RUNNING')
            return out

    def complete_job(self, job: dict[str, Any], result: dict[str, Any], now: datetime, *,
                     dependencies: dict[str, Any] | None = None) -> bool:
        """Ghi kết quả chỉ khi job vẫn RUNNING đúng token VÀ alert còn đúng fingerprint (không ghi đè kết quả mới).

        WI-03.2: dependencies = {'digests': {...}, 'generation_id': ...} của kết quả READY → lưu cùng transaction;
        kết quả khác READY hoặc không có dependencies → xóa dependency cũ (không theo dõi căn cứ đã hết hiệu lực)."""
        with self._tx() as c:
            cur = c.execute("UPDATE analysis_jobs SET state='SUCCEEDED', lease_until=NULL WHERE job_id=? AND "
                            "state='RUNNING' AND fencing_token=? AND lease_until>?",
                            (job['job_id'], job['fencing_token'], _iso(now)))
            if cur.rowcount != 1:
                return False
            alert = c.execute('SELECT fingerprint, status FROM alerts WHERE alert_id=?', (job['alert_id'],)).fetchone()
            if (alert is None or alert['status'] != 'OPEN'
                    or alert['fingerprint'] != job['fingerprint']):
                c.execute("UPDATE analysis_jobs SET state='SUPERSEDED' WHERE job_id=?", (job['job_id'],))
                return False
            status = 'READY' if result.get('status') == 'READY' else ('SKIPPED' if result.get('status') == 'SKIPPED'
                                                                       else 'FAILED')
            c.execute('UPDATE alerts SET analysis_status=?, analysis_json=?, analysis_fingerprint=?, updated_at=? '
                      'WHERE alert_id=?', (status, json.dumps(result, ensure_ascii=False, default=str),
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
            row = c.execute("SELECT 1 FROM analysis_jobs j JOIN alerts a ON a.alert_id=j.alert_id WHERE j.job_id=? "
                            "AND j.state='RUNNING' AND j.fencing_token=? AND j.lease_until>? AND a.status='OPEN' "
                            "AND a.fingerprint=j.fingerprint", (job['job_id'], job['fencing_token'], _iso(now))
                            ).fetchone()
            if row is None:
                return False
            c.execute("UPDATE alerts SET analysis_status=CASE WHEN analysis_json IS NULL THEN 'PENDING' ELSE 'STALE' "
                      "END, updated_at=? WHERE alert_id=?", (_iso(now), job['alert_id']))
            self._enqueue(c, job['alert_id'], job['fingerprint'], now, manual=True, keep_flag=True)
            return True

    # ------------------------------------------------------------------ WI-03.2 dependency (Adaptive P06)

    def dependency_watch(self, workspace: str, project_id: str) -> list[dict[str, Any]]:
        """Alert OPEN có kết quả đang được theo dõi: READY, hoặc STALE vì dữ liệu UNKNOWN. Dependency gắn fingerprint
        cũ (P06 fingerprint đã đổi) bị bỏ qua — nhánh upsert_findings đã xử lý."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT d.*, a.analysis_status FROM analysis_dependencies d JOIN alerts a ON a.alert_id=d.alert_id "
                "WHERE a.workspace=? AND a.project_id=? AND a.status='OPEN' AND a.fingerprint=d.fingerprint AND "
                "(a.analysis_status='READY' OR (a.analysis_status='STALE' AND d.unknown=1))",
                (workspace, project_id)).fetchall()
        return [{**dict(r), 'digests': json.loads(r['digests_json'])} for r in rows]

    def apply_dependency_check(self, watched: dict[str, Any], outcome: str, now: datetime) -> bool:
        """outcome: CHANGED → STALE + enqueue (cooldown) và bỏ theo dõi; UNKNOWN → STALE, giữ theo dõi; SAME khi đang
        UNKNOWN → READY lại (căn cứ y hệt). Compare-and-set trên bản đã đọc: kết quả mới ghi xen giữa không bị đè."""
        with self._tx() as c:
            cur = c.execute("SELECT 1 FROM analysis_dependencies d JOIN alerts a ON a.alert_id=d.alert_id WHERE "
                            "d.alert_id=? AND d.digests_json=? AND d.unknown=? AND d.fingerprint=? AND "
                            "a.fingerprint=d.fingerprint AND a.status='OPEN' AND a.analysis_status=?",
                            (watched['alert_id'], watched['digests_json'], watched['unknown'], watched['fingerprint'],
                             watched['analysis_status'])).fetchone()
            if cur is None:
                return False
            aid = watched['alert_id']
            if outcome == 'CHANGED':
                c.execute("UPDATE alerts SET analysis_status='STALE', updated_at=? WHERE alert_id=?", (_iso(now), aid))
                c.execute('DELETE FROM analysis_dependencies WHERE alert_id=?', (aid,))
                self._enqueue(c, aid, watched['fingerprint'], now)
            elif outcome == 'UNKNOWN':
                c.execute("UPDATE alerts SET analysis_status='STALE', updated_at=? WHERE alert_id=?", (_iso(now), aid))
                c.execute('UPDATE analysis_dependencies SET unknown=1, updated_at=? WHERE alert_id=?', (_iso(now), aid))
            elif outcome == 'SAME' and watched['unknown']:
                c.execute("UPDATE alerts SET analysis_status='READY', updated_at=? WHERE alert_id=?", (_iso(now), aid))
                c.execute('UPDATE analysis_dependencies SET unknown=0, updated_at=? WHERE alert_id=?', (_iso(now), aid))
            else:
                return False
            return True

    def dependencies(self, alert_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM analysis_dependencies WHERE alert_id=?', (alert_id,)).fetchone()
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
                            "(SELECT 1 FROM alerts a WHERE "
                            "a.alert_id=analysis_jobs.alert_id "
                            "AND a.status='OPEN' "
                            "AND a.fingerprint=analysis_jobs.fingerprint)",
                            (state, code[:60], _iso(now + timedelta(seconds=retry_after_s)), job['job_id'],
                             job['fencing_token'], _iso(now)))
            if cur.rowcount == 1 and final:
                c.execute("UPDATE alerts SET analysis_status='FAILED', updated_at=? WHERE alert_id=? AND fingerprint=?",
                          (_iso(now), job['alert_id'], job['fingerprint']))
            return state if cur.rowcount == 1 else 'LOST'

    def request_reanalysis(self, alert_id: str, now: datetime, *, min_interval_s: float = MANUAL_REANALYSIS_MIN_S,
                           max_pending: int = MANUAL_REANALYSIS_MAX_PENDING) -> tuple[bool, str, datetime | None]:
        """Người dùng yêu cầu phân tích lại MỘT cảnh báo (vd. kết quả cũ / chưa đủ bằng chứng). Có kiểm soát:
        cảnh báo còn OPEN; không có job QUEUED/RETRY_WAIT/RUNNING; lần phân tích gần nhất cách ≥ min_interval_s; số job
        đang chờ toàn kho ≤ max_pending (tránh gọi LLM hàng loạt). Job đi qua ProactiveWorker như mọi job khác (nhường
        Agent tương tác, MAX_JOBS_PER_CYCLE). → (đã xếp hàng?, mã lý do, thời điểm sớm nhất được phép)."""
        with self._tx() as c:
            alert = c.execute("SELECT status, fingerprint FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
            if alert is None or alert['status'] != 'OPEN':
                return False, 'NOT_OPEN', None
            busy = c.execute("SELECT state, manual FROM analysis_jobs WHERE alert_id=? AND state IN "
                             "('QUEUED','RETRY_WAIT','RUNNING')", (alert_id,)).fetchone()
            # Tắt tự động: job TỰ ĐỘNG tồn đọng đang tạm dừng → người dùng được yêu cầu (chuyển thành job manual, cùng
            # dòng, không xóa). Job đang chạy / đã là manual / tự động đang bật → đã có trong hàng đợi.
            automatic = self.auto_analyze and not self.auto_budget_reached(now, c)
            if busy and (automatic or busy['state'] == 'RUNNING' or busy['manual']):
                return False, 'ALREADY_QUEUED', None
            # Đẩy job tự động đang tạm dừng (chưa từng chạy): chỉ tính các lần phân tích THỰC SỰ đã bắt đầu.
            last_sql = ('MAX(last_analysis_started_at)' if busy else
                        'MAX(COALESCE(last_analysis_started_at, created_at))')
            last = c.execute(f'SELECT {last_sql} AS t FROM analysis_jobs WHERE alert_id=?',
                             (alert_id,)).fetchone()['t']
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
                (uuid.uuid4().hex, alert_id, alert['fingerprint'], _iso(now), _iso(now)))
            c.execute('UPDATE analysis_jobs SET manual=1 WHERE alert_id=? AND fingerprint=?',
                      (alert_id, alert['fingerprint']))
            c.execute("UPDATE alerts SET analysis_status='PENDING' WHERE alert_id=?", (alert_id,))
            return True, 'QUEUED', now

    def jobs(self, alert_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute('SELECT * FROM analysis_jobs WHERE alert_id=? ORDER BY '
                                                        'created_at', (alert_id,))]

    # ------------------------------------------------------------------ đọc + trạng thái user

    def get(self, alert_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM alerts WHERE alert_id=?', (alert_id,)).fetchone()
        return _decode(dict(row)) if row else None

    def list_alerts(self, workspace: str, project_ids: Iterable[str], member_id: str, *, status: str = 'OPEN',
                    rule: str | None = None, severity: str | None = None, include_dismissed: bool = False
                    ) -> list[dict[str, Any]]:
        pids = sorted(set(project_ids))
        if not pids:
            return []
        q = ('SELECT a.*, u.read_at, u.dismissed_at FROM alerts a LEFT JOIN alert_user_state u ON u.alert_id=a.alert_id '
             f'AND u.member_id=? WHERE a.workspace=? AND a.project_id IN ({",".join("?" * len(pids))}) AND a.status=?')
        args: list[Any] = [member_id, workspace, *pids, status]
        if rule:
            q += ' AND a.rule=?'
            args.append(rule)
        if severity:
            q += ' AND a.severity=?'
            args.append(severity)
        if not include_dismissed:
            q += ' AND u.dismissed_at IS NULL'
        q += " ORDER BY CASE a.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END, a.updated_at DESC"
        with self._lock:
            return [_decode(dict(r)) for r in self._conn.execute(q, args)]

    def mark(self, alert_id: str, member_id: str, now: datetime, *, dismiss: bool = False) -> None:
        col = 'dismissed_at' if dismiss else 'read_at'
        with self._lock:
            self._conn.execute(f'INSERT INTO alert_user_state (alert_id, member_id, {col}) VALUES (?,?,?) '
                               f'ON CONFLICT(alert_id, member_id) DO UPDATE SET {col}=excluded.{col}',
                               (alert_id, member_id, _iso(now)))


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    row['evidence'] = json.loads(row.pop('evidence_json') or '{}')
    raw = row.pop('analysis_json', None)
    row['analysis'] = json.loads(raw) if raw else None
    return row
