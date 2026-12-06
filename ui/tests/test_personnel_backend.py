from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

from shared.models import ApproverRole
from ui import agent_backend
from ui.agent_backend import AgentBackend, MemberOption, MyProject, MyProjectsView


def test_workspace_personnel_hides_projects_whose_access_is_no_longer_verified(monkeypatch):
    member_id = str(uuid.uuid4())
    project_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    projects_view = MyProjectsView(
        member=MemberOption(member_id=member_id, full_name='Workspace member'),
        projects=[
            MyProject(project_id=project_id, name=f'Project {index}', taskmate_role=ApproverRole.OWNER)
            for index, project_id in enumerate(project_ids)
        ],
        unverified=[],
        names_complete=True,
    )
    backend = object.__new__(AgentBackend)
    plane_port = object()
    backend.runtime = SimpleNamespace(plane=plane_port)
    backend.list_my_projects = Mock(return_value=projects_view)
    backend._member = Mock(return_value=SimpleNamespace(member_id=member_id))
    roster_member = SimpleNamespace(member_id=str(uuid.uuid4()), project_id=project_ids[0])

    def roster_for_project(project_id, snap):
        assert snap.project_id == project_id
        return {roster_member.member_id: roster_member}

    class Snapshot:
        def __init__(self, plane, project_id):
            assert plane is plane_port
            self.project_id = project_id

        def search_work_items(self):
            return SimpleNamespace(items=[], complete=True)

    def verify_access(current_member_id, project_id, snap):
        assert current_member_id == member_id
        assert snap.project_id == project_id
        if project_id == project_ids[0]:
            return 'OK', SimpleNamespace(taskmate_role=ApproverRole.OWNER), SimpleNamespace(role='ADMIN')
        return 'UNVERIFIED', None, None

    backend._roster_or_none = roster_for_project
    backend._access = verify_access

    monkeypatch.setattr(agent_backend, 'PlaneReadSnapshotBridge', Snapshot)

    result = backend.get_personnel_workspace_rosters('workspace-token')

    assert [item.project.project_id for item in result.projects] == [project_ids[0]]
    assert result.projects[0].roster_complete
    assert result.projects[0].work_items_complete
    assert result.projects[0].members == [roster_member]
    assert [project.project_id for project in result.unverified] == [project_ids[1]]
    assert 'ẩn' in result.unverified[0].note
