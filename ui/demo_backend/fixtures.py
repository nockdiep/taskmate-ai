"""Nạp mock JSON của UI demo và parse bằng model chung (shared.models).

Fixture sai schema => lỗi ngay khi khởi động, không để UI hiển thị dữ liệu sai cấu trúc.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import Field

from shared.models import (
    SCHEMA_VERSION,
    ApproverRole,
    InternalID,
    MemberSummary,
    NonEmptyStr,
    PlaneMemberID,
    PlaneProjectID,
    ProjectSummary,
    ProposalBatch,
    ProposedAction,
    ReviewRequest,
    StrictModel,
)

DEFAULT_FIXTURE_PATH = Path(__file__).resolve().parents[1] / 'mock' / 'demo_sandbox.json'


class DemoMembership(StrictModel):
    project_id: PlaneProjectID
    member_id: PlaneMemberID
    taskmate_role: ApproverRole


class DemoActor(StrictModel):
    """Danh bạ người dùng giả lập cho màn hình chọn actor. Không phải tài khoản thật."""
    actor_id: NonEmptyStr
    display_name: NonEmptyStr
    memberships: list[DemoMembership] = Field(min_length=1)

    def membership(self, project_id: str) -> DemoMembership | None:
        return next((m for m in self.memberships if m.project_id == project_id), None)


class ChatSeedMessage(StrictModel):
    role: Literal['USER', 'ASSISTANT']
    content: NonEmptyStr


class DemoFixture(StrictModel):
    fixture_version: NonEmptyStr
    schema_version: NonEmptyStr
    note: str | None = None
    projects: list[ProjectSummary]
    members: list[MemberSummary]
    demo_actors: list[DemoActor]
    proposal_batches: list[ProposalBatch] = Field(default_factory=list)
    proposed_actions: list[ProposedAction] = Field(default_factory=list)
    review_requests: list[ReviewRequest] = Field(default_factory=list)
    chat_seed: dict[InternalID, list[ChatSeedMessage]] = Field(default_factory=dict)


def check_fixture(fx: DemoFixture) -> list[str]:
    """Kiểm tra liên kết giữa các object (Pydantic chỉ kiểm tra từng object riêng lẻ)."""
    errors: list[str] = []
    if fx.schema_version != SCHEMA_VERSION:
        errors.append(f'schema_version fixture {fx.schema_version} != {SCHEMA_VERSION}')
    project_ids = {p.project_id for p in fx.projects}
    member_keys = {(m.project_id, m.member_id) for m in fx.members}
    actions = {a.action_id: a for a in fx.proposed_actions}
    for actor in fx.demo_actors:
        for ms in actor.memberships:
            if (ms.project_id, ms.member_id) not in member_keys:
                errors.append(f'{actor.actor_id}: membership {ms.project_id}/{ms.member_id} không có trong members')
    for a in fx.proposed_actions:
        if a.project_id not in project_ids:
            errors.append(f'{a.action_id}: project {a.project_id} không tồn tại')
        if not a.hash_is_valid():
            errors.append(f'{a.action_id}: payload_hash sai, hash đúng = {a.expected_payload_hash()}')
    for b in fx.proposal_batches:
        for aid in b.action_ids:
            if aid not in actions or actions[aid].batch_id != b.batch_id:
                errors.append(f'{b.batch_id}: action {aid} không thuộc batch')
    for rr in fx.review_requests:
        for aid in rr.action_ids:
            a = actions.get(aid)
            if a is None:
                errors.append(f'{rr.review_request_id}: action {aid} không tồn tại')
            elif rr.payload_hashes[aid] != a.payload_hash:
                errors.append(f'{rr.review_request_id}: payload_hash của {aid} lệch với action')
    return errors


def load_fixture(path: str | Path = DEFAULT_FIXTURE_PATH) -> DemoFixture:
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    fx = DemoFixture.model_validate(raw)
    errors = check_fixture(fx)
    if errors:
        raise ValueError('Mock UI không hợp lệ:\n- ' + '\n- '.join(errors))
    return fx
