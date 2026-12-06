"""Interface (Protocol) giữa UI/F06 backend và các module của nhánh khác.

Hiện mọi implementation trong ui/services/mock_*.py là MOCK để ghép luồng demo. Khi nhánh Agent, F03/RAG,
Validator, Plane/Executor có module thật, chỉ cần cung cấp object thỏa các Protocol dưới đây và truyền vào
`ProjectServices` (ui/demo_backend/service.py) — view và F06 backend không phải đổi.

Ranh giới quyền (đặc tả §2, §9, Q02):
- Agent, F03, F07 chỉ nhận `PlaneReader` (READ). Chỉ Executor nhận `PlaneWriter`.
- UI không bao giờ gọi `PlaneWriter`; mọi ghi đi qua F06 → F07 revalidate → Executor.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from shared.models import (
    ApproverRole,
    Approval,
    CreateWorkItemPayload,
    Execution,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    ProposedAction,
    Recommendation,
    RecommendAssigneesInput,
    ValidationResult,
    WorkItemSummary,
)


class PlaneReader(Protocol):
    def list_members(self, project_id: str) -> PaginatedResult[MemberSummary]: ...
    def list_cycles(self, project_id: str) -> PaginatedResult[PlaneRef]: ...
    def list_labels(self, project_id: str) -> PaginatedResult[PlaneRef]: ...
    def search_work_items(self, project_id: str, *, query: str | None = None,
                          assignee_id: str | None = None) -> PaginatedResult[WorkItemSummary]: ...
    def get_work_item(self, project_id: str, work_item_id: str) -> WorkItemSummary | None: ...
    def is_done(self, project_id: str, item: WorkItemSummary) -> bool: ...


class PlaneWriter(Protocol):
    """CHỈ Executor được giữ. Không đăng ký vào tool registry của Agent."""
    def create_work_item(self, project_id: str, payload: CreateWorkItemPayload, *, client_ref: str) -> str: ...
    def attach_cycle(self, project_id: str, work_item_id: str, cycle_id: str) -> None: ...
    def find_by_client_ref(self, project_id: str, client_ref: str) -> str | None: ...


class Recommender(Protocol):
    def recommend(self, inp: RecommendAssigneesInput, *, now: datetime) -> Recommendation: ...


class Validator(Protocol):
    def validate_proposal(self, action: ProposedAction, *, session_project_id: str,
                          now: datetime) -> ValidationResult: ...
    def required_role(self, action: ProposedAction, *, requester_member_id: str | None,
                      now: datetime) -> tuple[ApproverRole, list[str]]: ...
    def check_approver(self, action: ProposedAction, *, required: ApproverRole, actor_member_id: str,
                       actor_role: ApproverRole, actor_plane_role: str, now: datetime) -> tuple[bool, str]: ...
    def revalidate(self, action: ProposedAction, approval: Approval, *, session_project_id: str,
                   actor_member_id: str, actor_role: ApproverRole, actor_plane_role: str,
                   required: ApproverRole, now: datetime) -> ValidationResult: ...
    def verify_recommendation(self, rec: Recommendation, *, action_id: str, revision: int,
                              now: datetime) -> ValidationResult: ...


class Executor(Protocol):
    def execute(self, action: ProposedAction, approval: Approval, *, now: datetime) -> Execution: ...


def business_today(now: datetime) -> date:
    from shared.models import BUSINESS_TIMEZONE
    return now.astimezone(BUSINESS_TIMEZONE).date()
