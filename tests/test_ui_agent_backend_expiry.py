"""Expiry boundary của Review trên Dashboard/lịch sử và sau khi khởi động lại (AgentBackend + F06 + F08 candidates).

Chuyển nguyên văn từ ui/tests/test_ui_agent_backend.py: test này import executor.run_approved (find_candidates) để
xác nhận Approval hết hạn không thành ứng viên F08, nên phải nằm trong tests/ — nơi duy nhất ngoài executor/ được
phép import executor theo kiểm tra tĩnh G07 (tests/test_executor_f08.py, tests/test_config.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from shared.models import ActionStatus
from tests.agent_doubles import ScriptedLLM
from ui.tests.test_ui_agent_backend import F05, F05_ROUTE, OWNER, P, _body, _propose, make_backend


def test_expiry_boundary_dashboard_history_and_restart(tmp_path, monkeypatch):
    from ui import agent_backend
    from executor.run_approved import find_candidates
    from shared.models import ReviewDecisionInput

    b = make_backend(tmp_path, ScriptedLLM(list(F05_ROUTE), [F05]))
    try:
        tok, _ = _propose(b)
        [fresh] = b.get_review_view(tok).groups
        assert fresh.pending_actions and fresh.decidable_ids
    finally:
        b.close()
    b = make_backend(tmp_path, ScriptedLLM([]))
    try:
        tok = b.login_sandbox(OWNER, P)
        for delta in (-1, 0, 1):
            instant = fresh.review.expires_at + timedelta(microseconds=delta)
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return instant
            monkeypatch.setattr(agent_backend, 'datetime', Clock)
            _, result, rv = b.dashboard_views(tok)
            [g] = rv.groups
            assert bool(g.pending_actions) == bool(g.decidable_ids) == (delta < 0)
            status = ActionStatus.PENDING_REVIEW if delta < 0 else ActionStatus.EXPIRED
            assert g.actions[0].action.status == result.actions[0].action.status == status
            assert g.review.status == ('PENDING' if delta < 0 else 'EXPIRED')
        actor = b.whoami(tok)
        reviewer = b.runtime.reviewer(session_user_id=actor.actor_id, project_id=P,
                                      plane_member_id=actor.plane_member_id)
        response = b.runtime.review.submit_decisions(ReviewDecisionInput.model_validate(_body(fresh)),
                                                     reviewer=reviewer, now=fresh.review.expires_at)
        assert response.status == 'REJECTED'
        assert find_candidates(b.runtime.review, P, now=instant) == []
    finally:
        b.close()
