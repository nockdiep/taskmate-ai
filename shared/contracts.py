"""Minimal D0 interface additions; exact fields are a handoff proposal, not Plane API DTOs."""
from __future__ import annotations
from typing import Generic, Literal, TypeVar
from pydantic import Field, model_validator
from shared.models import (StrictModel, UtcModel, UtcDatetime, ErrorCode, EvidenceRef, WorkItemDraft,
                           PlaneProjectID, PlaneWorkItemID, InternalID, NonEmptyStr, PaginatedResult)

class WorkCandidate(StrictModel):
    """Proposed new/updated work before creating a ProposedAction; no write authority."""
    candidate_id: InternalID
    project_id: PlaneProjectID
    draft: WorkItemDraft
    source_ref: str | None = None
    existing_work_item_id: PlaneWorkItemID | None = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    needs_clarification: bool = False

T = TypeVar('T')
class ToolResult(UtcModel, Generic[T]):
    """Read-only tool boundary; incomplete reads must never be mistaken for absence.

    Nếu data là PaginatedResult thì read_complete PHẢI bằng data.complete — không để hai cờ mâu thuẫn.
    """
    tool_name: NonEmptyStr
    call_id: InternalID
    status: Literal['SUCCESS','ERROR','INCOMPLETE']
    data: T | None = None
    read_complete: bool
    error_code: ErrorCode | None = None
    provenance: str | None = None
    observed_at: UtcDatetime
    # Login stability fix: NGUYÊN NHÂN an toàn khi đọc lỗi/thiếu (mã ngắn, không body/token). INCOMPLETE vẫn mang
    # error_code=PAGINATION_INCOMPLETE như trước; cause_code là lỗi gốc (TIMEOUT/RATE_LIMITED/AUTH_FAILED/...).
    failure_reason: str | None = None
    cause_code: ErrorCode | None = None
    retry_after_s: float | None = Field(default=None, ge=0)
    @model_validator(mode='after')
    def coherent(self):
        if self.status == 'SUCCESS' and not self.read_complete:
            raise ValueError('SUCCESS requires read_complete=True')
        if self.status == 'ERROR' and self.error_code is None:
            raise ValueError('ERROR requires error_code')
        if self.status != 'SUCCESS' and self.read_complete:
            raise ValueError('ERROR/INCOMPLETE cannot be read_complete')
        if self.status == 'ERROR' and self.data is not None:
            raise ValueError('ERROR cannot carry data')
        if isinstance(self.data, PaginatedResult) and self.data.complete != self.read_complete:
            raise ValueError('read_complete must equal data.complete for paginated data')
        if self.status == 'SUCCESS' and (self.failure_reason or self.cause_code or self.retry_after_s is not None):
            raise ValueError('SUCCESS cannot carry a failure cause')
        return self
