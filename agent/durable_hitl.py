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
    PreparedEdit,
    ReviewEditRecord,
    ReviewEditRejection,
    ReviewOutcome,
    ReviewOutcomeItem,
    ReviewerContext,
    _Review,
    _Submission,
    known_requester,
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
                    # Tài liệu cũ (trước EDIT tại chỗ) không có hai khóa này.
                    edits=[ReviewEditRecord.model_validate(v) for v in raw.get("edits", [])],
                    edit_rejections={k: ReviewEditRejection.model_validate(v)
                                     for k, v in raw.get("edit_rejections", {}).items()},
                    # Tài liệu cũ (trước khi lưu requester) không có khóa → None; sai kiểu/rỗng → None. Không bao giờ
                    # suy ra người đề xuất (fail closed cho MEMBER; OWNER không bị ảnh hưởng).
                    requester_member_id=known_requester(raw.get("requester_member_id")),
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
            "edits": [v.model_dump(mode="json") for v in review.edits],
            "edit_rejections": {k: v.model_dump(mode="json") for k, v in review.edit_rejections.items()},
            "requester_member_id": review.requester_member_id,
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

    def requester_of(self, review_request_id: str) -> str | None:
        """Người đề xuất lưu BỀN trong document F06 → mọi process (UI, worker F08) và sau restart đọc cùng giá trị."""
        with self._lock:
            return super().requester_of(review_request_id)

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

    def submit_decisions(self, decision: ReviewDecisionInput, *, reviewer: ReviewerContext, now,
                         prepared_edits: dict[str, PreparedEdit] | None = None,
                         requester_member_id: str | None = None):
        with self._lock:
            # BEGIN IMMEDIATE giữ khóa ghi SQLite từ lúc ĐỌC LẠI đến lúc LƯU: kiểm tra revision/hash/quyết định/claim
            # và thay đổi (APPROVE, REJECT, EDIT, vô hiệu approval khi sửa sau duyệt) là một transaction nguyên tử,
            # kể cả khi process khác (F08 worker, backend khác) dùng cùng file. Document trong bộ nhớ có thể cũ nên
            # luôn nạp lại review đích từ DB trước khi xử lý.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._load(decision.review_request_id)
                response = super().submit_decisions(decision, reviewer=reviewer, now=now,
                                                    prepared_edits=prepared_edits,
                                                    requester_member_id=requester_member_id)
                review = self._reviews.get(decision.review_request_id)
                if review is not None:
                    self._save(review)     # commit
            finally:
                if self._conn.in_transaction:
                    self._conn.rollback()
                    self._load(decision.review_request_id)   # bỏ thay đổi trong bộ nhớ chưa được lưu
            return response

    def expire_if_due(self, review_request_id: str, now) -> bool:
        with self._lock:
            # Cùng transaction như submit_decisions: không lưu đè document mới hơn (EDIT/quyết định/consume của process
            # khác) bằng bản đọc cũ.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._load(review_request_id)
                result = super().expire_if_due(review_request_id, now)
                review = self._reviews.get(review_request_id)
                if review is not None:
                    self._save(review)     # commit
            finally:
                if self._conn.in_transaction:
                    self._conn.rollback()
                    self._load(review_request_id)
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

    def _claimed(self, action_id: str, revision: int) -> bool:
        return self.is_claimed(action_id, revision)

    def current_actions(self, review_request_id: str):
        with self._lock:
            return super().current_actions(review_request_id)

    def edit_history(self, review_request_id: str):
        with self._lock:
            return super().edit_history(review_request_id)

    def edit_rejections(self, review_request_id: str):
        with self._lock:
            return super().edit_rejections(review_request_id)

    def is_claimed(self, action_id: str, revision: int) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM hitl_execution_claims WHERE action_id=? AND revision=?",
                (action_id, revision)).fetchone() is not None

    def review_thread_ids(self, project_id: str) -> set[str]:
        with self._lock:
            return {review.request.thread_id for review in self._reviews.values()
                    if review.project_id == project_id}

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

    def record_prewrite_invalidation(self, approval: Approval, *, now) -> bool:
        """Close an existing claim after the executor proves pre-write invalidation."""
        rid = approval.review_request_id
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._load(rid)
                review = self._reviews.get(rid)
                if review is None:
                    return False
                for index, current in enumerate(review.approvals):
                    if current != approval or current.consumed_at or current.invalidated_at:
                        continue
                    cur = self._conn.execute("""
                        UPDATE hitl_execution_claims SET status='INVALIDATED'
                        WHERE action_id=? AND revision=? AND approval_id=?
                          AND status='STARTED' AND execution IS NULL
                    """, (approval.action_id, approval.revision, approval.approval_id))
                    if cur.rowcount != 1:
                        return False
                    review.approvals[index] = Approval.model_validate({
                        **current.model_dump(), "invalidated_at": now,
                    })
                    self._save(review)
                    return True
                return False
            finally:
                if self._conn.in_transaction:
                    self._conn.rollback()
                    self._load(rid)

    def _review_of_approval(self, approval_id: str) -> str | None:
        return next((rid for rid, r in self._reviews.items()
                     if any(a.approval_id == approval_id for a in r.approvals)), None)

    def consume_approval(self, approval_id: str, *, now) -> None:
        with self._lock:
            rid = self._review_of_approval(approval_id)
            if rid is None:
                self._load()                      # approval có thể do process khác vừa ghi
                rid = self._review_of_approval(approval_id)
            if rid is None:
                raise ApprovalNotFoundError(f"approval not found: {approval_id}")
            # Cùng transaction như submit_decisions: nạp lại document đích từ DB rồi mới sửa, để không lưu đè quyết
            # định/EDIT mà process khác (UI) vừa ghi bằng bản trong bộ nhớ đã cũ.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._load(rid)
                review = self._reviews.get(rid)
                for index, approval in enumerate(review.approvals if review else []):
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
                    review.approvals[index] = Approval.model_validate({**approval.model_dump(), "consumed_at": now})
                    self._save(review)     # commit
                    return
                raise ApprovalNotFoundError(f"approval not found: {approval_id}")
            finally:
                if self._conn.in_transaction:
                    self._conn.rollback()
                    self._load(rid)        # bỏ thay đổi trong bộ nhớ chưa được lưu
