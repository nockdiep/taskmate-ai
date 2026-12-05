"""C1 — requester_member_id lưu BỀN trong document F06 (không còn in-memory của process UI).

F07 revalidate (process F08 riêng) cần người đề xuất để chỉ cho MEMBER duyệt việc của chính mình. Trước đây giá trị chỉ
nằm trong bộ nhớ process UI → worker luôn thấy None → approval MEMBER hợp lệ bị chặn F07-ROLE-001 mãi mãi.

OFFLINE: Plane MOCK + roster REST v2 giả (harness của test_workspace_plane_roles); worker mở store F06 RIÊNG (= process
khác). Kiểm tra: thực thi qua worker, sau restart, document cũ thiếu khóa, requester sai / sai kiểu → fail closed.

Phạm vi MVP không cho Member đăng nhập (ui.agent_backend.PlaneRoleDirectory). File này kiểm tra ENGINE F06/F07 (giữ
nguyên) bên dưới chính sách đăng nhập, nên dùng _EngineMemberDirectory — CHỈ trong test — ánh xạ contributor → MEMBER.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agent.durable_hitl import SQLiteReviewService
from runtime.wiring import RequesterTrackingReviewService
from shared.models import ActionStatus, ApproverRole, CreateWorkItemPayload
from tests.agent_doubles import ScriptedLLM
from tests.f07_helpers import action as make_action
from tests.test_workspace_plane_roles import M1, OWNER_M, SBX, TITLE, Env, _approve_pending, _propose
from ui.agent_backend import AgentActor, PlaneRoleDirectory, plane_actor_id


class _EngineMemberDirectory(PlaneRoleDirectory):
    """KHÔNG phải chính sách sản phẩm: chỉ để chạy lại luồng MEMBER của engine F07/F06 (contributor → MEMBER)."""

    @staticmethod
    def _member(m):
        return (m is not None and m.status == 'active' and m.eligible is True and m.role == 'project:contributor')

    def scope_of(self, member, *, owners=None):
        return super().scope_of(member, owners=owners) or ('MEMBER' if self._member(member) else None)

    def role_of(self, member, *, owners=None):
        return super().role_of(member, owners=owners) or (ApproverRole.MEMBER if self._member(member) else None)

    def entry(self, member_id, project_id, member=None):
        if member is not None and self._member(member) and member.member_id == member_id:
            return AgentActor(plane_actor_id(member_id), member.preferred_name, project_id, member_id,
                              ApproverRole.MEMBER, 'MEMBER')
        return super().entry(member_id, project_id, member=member)

ROLE_001 = 'F07-ROLE-001'
MISSING = object()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX)], [{'title': TITLE, 'project_text': 'Sandbox'}]),
            directory_cls=_EngineMemberDirectory)
    yield e
    e.backend.close()


def _member_self_approval(env):
    """M1 (Plane contributor → MEMBER) đề xuất việc chưa giao rồi tự duyệt. Trả (action, review_request_id)."""
    b = env.backend
    tok = b.select_project(b.login_member(M1), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    [group] = b.get_review_view(tok).groups
    assert group.actions[0].required_role.value == 'MEMBER' and group.actions[0].can_decide
    return _approve_pending(b, tok), group.review.review_request_id


def _set_stored_requester(env, rid, value):
    """Sửa trực tiếp document F06 trên đĩa (mô phỏng dữ liệu cũ / bị hỏng). MISSING = xóa hẳn khóa."""
    with sqlite3.connect(env.data / 'agent_review.sqlite3') as conn:
        (doc,) = conn.execute('SELECT document FROM hitl_review_documents WHERE review_request_id=?', (rid,)).fetchone()
        raw = json.loads(doc)
        if value is MISSING:
            raw.pop('requester_member_id', None)
        else:
            raw['requester_member_id'] = value
        conn.execute('UPDATE hitl_review_documents SET document=? WHERE review_request_id=?',
                     (json.dumps(raw, ensure_ascii=False), rid))


def _stored_document(env, rid):
    with sqlite3.connect(env.data / 'agent_review.sqlite3') as conn:
        (doc,) = conn.execute('SELECT document FROM hitl_review_documents WHERE review_request_id=?', (rid,)).fetchone()
    return json.loads(doc)


def _blocked_by_role(results):
    return results and all(r.execution is None and r.status != ActionStatus.SUCCESS
                           and any(e.policy_rule_id == ROLE_001 for e in r.errors) for r in results)


# --------------------------------------------------------------------------- ghi bền + đọc chéo process


def test_requester_is_persisted_in_f06_document_and_read_by_another_store(env):
    _, rid = _member_self_approval(env)
    assert _stored_document(env, rid)['requester_member_id'] == M1
    other = RequesterTrackingReviewService(env.data / 'agent_review.sqlite3')   # store của process khác
    try:
        assert other.requester_of(rid) == M1
    finally:
        other.close()


def test_member_self_approval_executes_via_separate_worker_store(env):
    action, _ = _member_self_approval(env)
    results = env.run_worker(retry_after_s=0)
    assert [(r.action_id, r.status) for r in results] == [(action.action_id, ActionStatus.SUCCESS)]
    assert [(r['step'], r['project_id']) for r in env.plane.requests] == [('CREATE', SBX)]
    # Không thực thi lặp: approval đã consume.
    assert env.run_worker(max_polls=2, retry_after_s=0) == [] and len(env.plane.requests) == 1


def test_member_self_approval_executes_after_backend_restart(env):
    action, rid = _member_self_approval(env)
    env.backend.close()
    env.backend = env.make_backend()                          # restart UI: bộ nhớ process cũ mất hết
    assert env.backend.runtime.review.requester_of(rid) == M1
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert [r.status for r in env.run_worker(approved_from=cutoff, retry_after_s=0)] == [ActionStatus.SUCCESS]
    tok = env.backend.select_project(env.backend.login_member(M1), SBX)
    assert env.backend.get_result_view(tok).find(action.action_id).action.status == ActionStatus.SUCCESS


# --------------------------------------------------------------------------- fail closed


@pytest.mark.parametrize('stored', [MISSING, None, '', '   ', 123, ['x'], {'id': M1}],
                         ids=['legacy-missing-key', 'null', 'empty', 'blank', 'int', 'list', 'object'])
def test_missing_or_malformed_requester_blocks_member_approval(env, stored):
    _, rid = _member_self_approval(env)
    _set_stored_requester(env, rid, stored)
    assert _blocked_by_role(env.run_worker(retry_after_s=0))
    assert env.plane.requests == []


def test_wrong_requester_blocks_member_approval(env):
    _, rid = _member_self_approval(env)
    _set_stored_requester(env, rid, OWNER_M)                  # người đề xuất ghi nhận ≠ người duyệt MEMBER
    assert _blocked_by_role(env.run_worker(retry_after_s=0))
    assert env.plane.requests == []


def test_legacy_document_without_requester_still_executes_owner_approval(env):
    """Tương thích dữ liệu cũ: thiếu requester chỉ chặn MEMBER; OWNER (admin) duyệt việc chưa giao vẫn chạy."""
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    [group] = b.get_review_view(tok).groups
    action = _approve_pending(b, tok)
    _set_stored_requester(env, group.review.review_request_id, MISSING)
    assert [(r.action_id, r.status) for r in env.run_worker(retry_after_s=0)] == [
        (action.action_id, ActionStatus.SUCCESS)]


# --------------------------------------------------------------------------- mức F06 (đơn vị)


def test_requester_is_written_once_and_reloaded_by_new_instance(tmp_path):
    path = tmp_path / 'review.sqlite3'
    svc = SQLiteReviewService(path)
    try:
        action = make_action(CreateWorkItemPayload(title='Viết tài liệu triển khai'))
        now = datetime.now(timezone.utc)
        req = svc.open_review(thread_id='t1', batch=None, actions=[action], requester_member_id='m-a',
                              summary='s', now=now)
        # Chạy lại node (idempotent): KHÔNG ghi đè người đề xuất đã lưu.
        again = svc.open_review(thread_id='t1', batch=None, actions=[action], requester_member_id='m-b',
                                summary='s', now=now)
        assert again.review_request_id == req.review_request_id
        assert svc.requester_of(req.review_request_id) == 'm-a'
        assert svc.requester_of('khong-ton-tai') is None
    finally:
        svc.close()
    fresh = SQLiteReviewService(path)
    try:
        assert fresh.requester_of(req.review_request_id) == 'm-a'
    finally:
        fresh.close()


@pytest.mark.parametrize('given', [None, '', '   '])
def test_review_opened_without_requester_stores_none_in_memory_and_on_disk(tmp_path, given):
    path = tmp_path / 'review.sqlite3'
    svc = SQLiteReviewService(path)
    try:
        req = svc.open_review(thread_id='t1', batch=None, actions=[make_action(CreateWorkItemPayload(title='X'))],
                              requester_member_id=given, summary='s', now=datetime.now(timezone.utc))
        assert svc.requester_of(req.review_request_id) is None
    finally:
        svc.close()
    fresh = SQLiteReviewService(path)
    try:
        assert fresh.requester_of(req.review_request_id) is None
    finally:
        fresh.close()
