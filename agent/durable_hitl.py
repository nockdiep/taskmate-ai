"""SQLite-backed F06 state for WI-17.

This is a persistence adapter for the existing Agent graph, not a second
workflow.  LangGraph remains responsible for interrupt/resume; this service is
the backend authority for review requests, proposals, submissions and approval
records that the resumed graph reads again.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from agent.hitl import (
    ApprovalNotFoundError,
    ApprovalConsumptionError,
    ExecutionClaimMismatch,
    InMemoryReviewService,
    ReviewOutcome,
    ReviewOutcomeItem,
    ReviewerContext,
    _Review,
    _Submission,
)
from shared.models import Approval, Execution, ProposedAction, ReviewDecisionInput, ReviewDecisionResponse, ReviewRequest


class SQLiteReviewService(InMemoryReviewService):
    """Durable, single-backend-process F06 implementation.

    A separate SQLite connection from LangGraph's checkpointer prevents their
    transaction lifecycles from interfering.  Every accepted/rejected
    submission is committed before ``AgentRunner`` issues ``Command(resume)``.
    """

    def __init__(self, path: str | Path) -> None:
        super().__init__()
        # One re-entrant lock protects both inherited F06 state and the complete
        # SQLite transaction.  AgentRunner locks per thread, so this store-level
        # lock is still required when different workflow threads run concurrently.
        self._lock = threading.RLock()
        self._allow_edit = True
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._conn = sqlite3.connect(str(p), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS hitl_review_documents(
                    review_request_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    batch_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    document TEXT NOT NULL,
                    UNIQUE(thread_id, batch_key)
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS hitl_execution_claims(
                    action_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    approval_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    claimed_at TEXT NOT NULL,
                    execution TEXT,
                    PRIMARY KEY(action_id, revision)
                )
            """)
            self._conn.commit()
            self._load()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _load(self, review_request_id: str | None = None) -> None:
        with self._lock:
            if review_request_id is None:
                rows = self._conn.execute("SELECT document FROM hitl_review_documents")
            else:
                rows = self._conn.execute("SELECT document FROM hitl_review_documents WHERE review_request_id=?",
                                          (review_request_id,))
            for row in rows.fetchall():
                raw = json.loads(row[0])
                request = ReviewRequest.model_validate(raw["request"])
                review = _Review(
                    request=request,
                    project_id=raw["project_id"],
                    actions={k: ProposedAction.model_validate(v) for k, v in raw["actions"].items()},
                    decisions={k: ReviewOutcomeItem.model_validate(v) for k, v in raw["decisions"].items()},
                    approvals=[Approval.model_validate(v) for v in raw["approvals"]],
                    submissions={k: _Submission(v["reviewer_id"], v["fingerprint"],
                                                ReviewDecisionResponse.model_validate(v["response"]))
                                 for k, v in raw["submissions"].items()},
                )
                self._reviews[request.review_request_id] = review
                self._open_index[(request.thread_id, raw["batch_key"])] = request.review_request_id

    def reload(self) -> None:
        """Đọc lại mọi review từ DB. Process F08 riêng (executor/run_approved.py) cập nhật CÙNG file (consume_approval):
        DB là nguồn đúng, bản trong bộ nhớ của process UI có thể cũ."""
        self._load()

    @staticmethod
    def _batch_key(review: _Review) -> str:
        return review.request.batch_id or ",".join(sorted(review.actions))

    def _save(self, review: _Review) -> None:
        raw = {
            "request": review.request.model_dump(mode="json"),
            "project_id": review.project_id,
            "actions": {k: v.model_dump(mode="json") for k, v in review.actions.items()},
            "decisions": {k: v.model_dump(mode="json") for k, v in review.decisions.items()},
            "approvals": [v.model_dump(mode="json") for v in review.approvals],
            "submissions": {k: {"reviewer_id": v.reviewer_id, "fingerprint": v.fingerprint,
                                  "response": v.response.model_dump(mode="json")}
                            for k, v in review.submissions.items()},
            "batch_key": self._batch_key(review),
        }
        with self._lock:
            with self._conn:
                self._conn.execute("""
                    INSERT INTO hitl_review_documents(review_request_id,thread_id,batch_key,status,document)
                    VALUES(?,?,?,?,?)
                    ON CONFLICT(review_request_id) DO UPDATE SET
                        status=excluded.status, document=excluded.document
                """, (review.request.review_request_id, review.request.thread_id, raw["batch_key"],
                      review.request.status, json.dumps(raw, ensure_ascii=False, separators=(",", ":"))))

    def open_review(self, **kwargs):
        with self._lock:
            request = super().open_review(**kwargs)
            self._save(self._reviews[request.review_request_id])
            return request

    def get_request(self, review_request_id: str) -> ReviewRequest | None:
        with self._lock:
            return super().get_request(review_request_id)

    def approvals(self, review_request_id: str) -> list[Approval]:
        with self._lock:
            return super().approvals(review_request_id)

    def get_approval(self, approval_id: str) -> Approval | None:
        with self._lock:
            return super().get_approval(approval_id)

    def get_outcome(self, review_request_id: str) -> ReviewOutcome | None:
        with self._lock:
            return super().get_outcome(review_request_id)

    def submit_decisions(self, decision: ReviewDecisionInput, *, reviewer: ReviewerContext, now):
        with self._lock:
            # Nạp lại review đích từ DB trước khi xử lý và lưu: document cũ trong bộ nhớ không được ghi đè approval
            # mà process F08 riêng đã consume (đa process trên cùng SQLite).
            self._load(decision.review_request_id)
            response = super().submit_decisions(decision, reviewer=reviewer, now=now)
            review = self._reviews.get(decision.review_request_id)
            if review is not None:
                self._save(review)
            return response

    def expire_if_due(self, review_request_id: str, now) -> bool:
        with self._lock:
            self._load(review_request_id)  # không lưu đè document mới hơn do process F08 ghi
            result = super().expire_if_due(review_request_id, now)
            review = self._reviews.get(review_request_id)
            if review is not None:
                self._save(review)
            return result

    def claim_execution(self, action: ProposedAction, approval: Approval, *, now) -> bool:
        """Claim before F08. Existing STARTED means unknown; it is never blindly retried."""
        with self._lock, self._conn:
            cur = self._conn.execute("""
                INSERT OR IGNORE INTO hitl_execution_claims
                    (action_id,revision,approval_id,status,claimed_at,execution)
                VALUES(?,?,?,?,?,NULL)
            """, (action.action_id, action.revision, approval.approval_id, "STARTED", now.isoformat()))
        return cur.rowcount == 1

    def is_claimed(self, action_id: str, revision: int) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM hitl_execution_claims WHERE action_id=? AND revision=?",
                (action_id, revision)).fetchone() is not None

    def get_execution(self, action_id: str, revision: int) -> Execution | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT approval_id, execution FROM hitl_execution_claims WHERE action_id=? AND revision=?",
                (action_id, revision)).fetchone()
            if not row or not row[1]:
                return None
            execution = Execution.model_validate_json(row[1])
            if (execution.action_id, execution.revision, execution.approval_id) != (action_id, revision, row[0]):
                raise ExecutionClaimMismatch("stored execution does not match its claim")
            return execution

    def save_execution(self, execution: Execution) -> None:
        """Bind the result to the STARTED claim of exactly (action_id, revision, approval_id); never overwrite."""
        with self._lock, self._conn:
            cur = self._conn.execute("""
                UPDATE hitl_execution_claims SET status=?, execution=?
                WHERE action_id=? AND revision=? AND approval_id=?
                  AND status='STARTED' AND execution IS NULL
            """, (execution.status.value, execution.model_dump_json(),
                  execution.action_id, execution.revision, execution.approval_id))
        if cur.rowcount != 1:
            raise ExecutionClaimMismatch("no STARTED claim matches action_id/revision/approval_id")

    def consume_approval(self, approval_id: str, *, now) -> None:
        with self._lock:
            for review in self._reviews.values():
                for index, approval in enumerate(review.approvals):
                    if approval.approval_id != approval_id:
                        continue
                    if approval.decision.value != "APPROVE" or approval.invalidated_at is not None:
                        raise ApprovalConsumptionError("only a non-invalidated APPROVE can be consumed")
                    execution = self.get_execution(approval.action_id, approval.revision)
                    if execution is None or execution.approval_id != approval.approval_id:
                        raise ApprovalConsumptionError("approval has no matching durable execution")
                    if approval.consumed_at is not None:
                        return  # valid durable execution + already consumed: idempotent no-op
                    # Re-validate instead of model_copy so Approval invariants remain enforced.
                    consumed = Approval.model_validate({**approval.model_dump(), "consumed_at": now})
                    review.approvals[index] = consumed
                    try:
                        self._save(review)
                    except Exception:
                        review.approvals[index] = approval
                        raise
                    return
            raise ApprovalNotFoundError(f"approval not found: {approval_id}")
