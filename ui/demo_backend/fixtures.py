"""Nạp mock JSON của UI demo và parse bằng model chung (shared.models).

Fixture sai schema => lỗi ngay khi khởi động, không để UI hiển thị dữ liệu sai cấu trúc.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import Field

from shared.models import (
    SCHEMA_VERSION,
    ApproverRole,
    InternalID,
    MemberSummary,
    NonEmptyStr,
    PlaneRef,
    PlaneMemberID,
    PlaneProjectID,
    ProjectSummary,
    ProposalBatch,
    ProposedAction,
    ReviewRequest,
    SkillProfile,
    StrictModel,
    WorkItemSummary,
)
from shared.hashing import compute_source_hash, normalize_source_text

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


class PlaneProjectSeed(StrictModel):
    """Dữ liệu READ giả lập của một project trên Plane (mock adapter đọc từ đây; Executor mock ghi vào bản sao)."""
    cycles: list[PlaneRef] = Field(default_factory=list)
    labels: list[PlaneRef] = Field(default_factory=list)
    states: list[PlaneRef] = Field(default_factory=list)
    done_state_ids: list[NonEmptyStr] = Field(default_factory=list)
    work_items: list[WorkItemSummary] = Field(default_factory=list)


class MemberLeave(StrictModel):
    """Lịch nghỉ đã biết (dữ liệu NGOÀI Plane, WI-03) — F03 dùng để cảnh báo xung đột, không tự loại người."""
    member_id: PlaneMemberID
    project_id: PlaneProjectID
    start: date
    end: date
    provenance: NonEmptyStr


class MeetingSource(StrictModel):
    """Biên bản giả lập làm nguồn cho lô F02 mẫu (để demo duyệt theo lô)."""
    source_id: NonEmptyStr
    project_id: PlaneProjectID
    text: NonEmptyStr
    provenance: NonEmptyStr


class DemoFixture(StrictModel):
    fixture_version: NonEmptyStr
    schema_version: NonEmptyStr
    note: str | None = None
    projects: list[ProjectSummary]
    members: list[MemberSummary]
    demo_actors: list[DemoActor]
    plane_seed: dict[PlaneProjectID, PlaneProjectSeed] = Field(default_factory=dict)
    skill_profiles: list[SkillProfile] = Field(default_factory=list)
    member_leaves: list[MemberLeave] = Field(default_factory=list)
    meeting_sources: list[MeetingSource] = Field(default_factory=list)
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
    errors += _check_plane_seed(fx, project_ids, member_keys)
    errors += _check_meeting_spans(fx)
    return errors


def _check_plane_seed(fx: DemoFixture, project_ids: set[str], member_keys: set[tuple[str, str]]) -> list[str]:
    errors: list[str] = []
    item_owner: dict[str, tuple[str, list[str]]] = {}
    for pid, seed in fx.plane_seed.items():
        if pid not in project_ids:
            errors.append(f'plane_seed: project {pid} không tồn tại')
        refs = {r.id for r in [*seed.cycles, *seed.labels, *seed.states]}
        for r in [*seed.cycles, *seed.labels, *seed.states]:
            if r.project_id != pid:
                errors.append(f'plane_seed[{pid}]: {r.kind} {r.id} thuộc project khác')
        for w in seed.work_items:
            if w.project_id != pid:
                errors.append(f'plane_seed[{pid}]: {w.work_item_id} thuộc project khác')
            for ref in [w.state_id, w.cycle_id, *w.label_ids]:
                if ref is not None and ref not in refs:
                    errors.append(f'plane_seed[{pid}]: {w.work_item_id} trỏ tới {ref} không tồn tại')
            for m in w.assignee_ids:
                if (pid, m) not in member_keys:
                    errors.append(f'plane_seed[{pid}]: {w.work_item_id} giao cho {m} không phải member')
            item_owner[w.work_item_id] = (pid, w.assignee_ids)
    for lv in fx.member_leaves:
        if (lv.project_id, lv.member_id) not in member_keys or lv.end < lv.start:
            errors.append(f'lịch nghỉ {lv.member_id}: không phải member của {lv.project_id} hoặc ngày sai')
    for sp in fx.skill_profiles:
        if (sp.project_id, sp.member_id) not in member_keys:
            errors.append(f'{sp.skill_id}: member {sp.member_id} không thuộc {sp.project_id}')
        for ev in sp.evidence:
            owner = item_owner.get(ev.source_id)
            if ev.kind == 'PLANE_WORK_ITEM' and (owner is None or owner[0] != sp.project_id
                                                 or sp.member_id not in owner[1]):
                errors.append(f'{sp.skill_id}: evidence {ev.source_id} không phải việc của {sp.member_id}')
    return errors


def _check_meeting_spans(fx: DemoFixture) -> list[str]:
    """MEETING_SPAN phải trỏ đúng biên bản: source_hash khớp và đoạn [start, end) đúng bằng excerpt."""
    errors: list[str] = []
    sources = {m.source_id: m for m in fx.meeting_sources}
    for a in fx.proposed_actions:
        for ev in a.evidence_refs:
            if ev.kind != 'MEETING_SPAN':
                continue
            src = sources.get(ev.source_id)
            if src is None:
                errors.append(f'{a.action_id}: biên bản {ev.source_id} không có trong meeting_sources')
                continue
            if ev.source_hash != compute_source_hash(src.text):
                errors.append(f'{a.action_id}: source_hash sai, đúng = {compute_source_hash(src.text)}')
            text = normalize_source_text(src.text)
            if ev.excerpt is not None and text[ev.span_start:ev.span_end] != ev.excerpt:
                errors.append(f'{a.action_id}: span [{ev.span_start}, {ev.span_end}) không khớp excerpt')
    return errors


def load_fixture(path: str | Path = DEFAULT_FIXTURE_PATH) -> DemoFixture:
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    fx = DemoFixture.model_validate(raw)
    errors = check_fixture(fx)
    if errors:
        raise ValueError('Mock UI không hợp lệ:\n- ' + '\n- '.join(errors))
    return fx
