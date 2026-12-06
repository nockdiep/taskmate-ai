"""Dữ liệu mock dùng chung cho tests/test_f07_*.py (dự án MiniShop giả lập, không gọi Plane)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from shared.errors import PolicyRuleId
from shared.hashing import compute_payload_hash, compute_source_hash, normalize_source_text
from shared.models import (
    ApproverRole,
    DuplicateCandidate,
    EvidenceRef,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    ProposedAction,
    WorkItemSummary,
)
from validator.context import AuthenticatedActorContext, InMemoryPlaneSnapshot

P = 'proj-minishop'
OTHER = 'proj-other'
NOW = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)     # 10:00 ngày 20/11 giờ Việt Nam
TODAY_VN = date(2026, 11, 20)
YESTERDAY_VN = date(2026, 11, 19)
FP = 'f' * 64                                                # before_state_fingerprint hợp lệ về dạng

SCHEMA, UPDATE, SCOPE, READ, ROLE, F03 = (r.value for r in (
    PolicyRuleId.SCHEMA_001, PolicyRuleId.UPDATE_001, PolicyRuleId.SCOPE_001, PolicyRuleId.READ_001,
    PolicyRuleId.ROLE_001, PolicyRuleId.F03_001))

MEETING_ID = 'meet-2026-11-18'
MEETING_TEXT = 'Biên bản họp sprint 12\r\nChốt: Hà sửa lỗi treo giỏ hàng trống.\r\nKhoa xem lại API thanh toán.\r\n'
MEETING_NORM = normalize_source_text(MEETING_TEXT)
MEETING_EXCERPT = 'Hà sửa lỗi treo giỏ hàng trống'


def member(mid, *, project=P, eligible=True, status='active', role='member'):
    return MemberSummary(member_id=mid, project_id=project, display_name=mid, status=status, role=role,
                         eligible=eligible, fetched_at=NOW)


def ref(rid, kind, project=P):
    return PlaneRef(id=rid, project_id=project, name=rid, kind=kind)


def wi(wid, *, project=P, assignees=(), priority=None, cycle_id=None, title=None):
    return WorkItemSummary(work_item_id=wid, project_id=project, title=title or wid, assignee_ids=list(assignees),
                           priority=priority, cycle_id=cycle_id, created_at=NOW, updated_at=NOW)


def page(items, complete=True):
    return PaginatedResult(items=items, complete=complete, next_cursor=None if complete else 'cur-2', fetched_at=NOW)


MEMBERS = [member('m-hung', role='admin'), member('m-ha'), member('m-khoa'),
           member('m-guest', role='guest', eligible=False), member('m-off', eligible=False),
           member('m-left', status='removed'), member('m-foreign', project=OTHER)]
WORK_ITEMS = [wi('wi-16', assignees=['m-ha'], priority='low', title='Sửa lỗi đăng nhập'),
              wi('wi-17', assignees=['m-khoa'], priority='high', cycle_id='c-s12', title='API thanh toán'),
              wi('wi-18', title='Viết tài liệu'),
              wi('wi-foreign', project=OTHER)]


def snapshot(*, members_complete=True, wi_complete=True, labels_complete=True, cycles_complete=True,
             work_items=None):
    return InMemoryPlaneSnapshot(
        P,
        members=page(MEMBERS, members_complete),
        cycles=page([ref('c-s12', 'CYCLE'), ref('c-foreign', 'CYCLE', OTHER)], cycles_complete),
        labels=page([ref('l-backend', 'LABEL'), ref('l-foreign', 'LABEL', OTHER)], labels_complete),
        states=page([ref('s-todo', 'STATE')]),
        work_items=page(WORK_ITEMS if work_items is None else work_items, wi_complete),
    )


def actor(member_id='m-ha', role=ApproverRole.MEMBER, plane_role='member', *, project=P, actor_id=None):
    return AuthenticatedActorContext.from_server_session(
        actor_id=actor_id or f'u-{member_id}', project_id=project, plane_member_id=member_id,
        taskmate_role=role, plane_role=plane_role, authenticated_at=NOW)


OWNER_CTX = actor('m-hung', ApproverRole.OWNER, 'admin')
HA = actor('m-ha')
KHOA = actor('m-khoa')
GUEST = actor('m-guest', ApproverRole.MEMBER, 'guest')


def action(payload, *, project_id=P, read_complete=True, evidence=(), revision=1, action_id='act-1',
           fingerprint='auto', **kw):
    if fingerprint == 'auto':
        fingerprint = None if payload.operation == 'CREATE_WORK_ITEM' else FP
    h = compute_payload_hash(action_id=action_id, project_id=project_id, operation=payload.operation,
                             revision=revision, payload=payload)
    return ProposedAction(action_id=action_id, project_id=project_id, source_feature='F05',
                          operation=payload.operation, payload=payload, evidence_refs=list(evidence),
                          read_complete=read_complete, assignment_resolution='EXPLICIT_RESOLVED',
                          before_state_fingerprint=fingerprint, revision=revision, payload_hash=h, status='DRAFT',
                          created_at=NOW, **kw)


def raw(a: ProposedAction, **top_level):
    d = a.model_dump(mode='json')
    d.update(top_level)
    return d


def wi_evidence(source_id='wi-16', project_id=P, **kw):
    base = dict(kind='PLANE_WORK_ITEM', source_id=source_id, project_id=project_id, provenance='plane_read',
                captured_at=NOW)
    base.update(kw)
    return EvidenceRef(**base)


def meeting_evidence(*, start=None, end=None, excerpt=None, source_hash=None, project_id=P, source_id=MEETING_ID):
    s = MEETING_NORM.index(MEETING_EXCERPT) if start is None else start
    e = s + len(MEETING_EXCERPT) if end is None else end
    return EvidenceRef(kind='MEETING_SPAN', source_id=source_id, project_id=project_id,
                       source_hash=source_hash or compute_source_hash(MEETING_TEXT), span_start=s, span_end=e,
                       excerpt=MEETING_EXCERPT if excerpt is None else excerpt, provenance='f02_extract',
                       captured_at=NOW)


def dup(work_item_id='wi-16'):
    return DuplicateCandidate(work_item_id=work_item_id, title='Ứng viên trùng', match_basis='title', observed_at=NOW)
