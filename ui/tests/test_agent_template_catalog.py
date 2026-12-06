from __future__ import annotations

from agent.ports import TemplateCatalogError
from ui.services.agent_template_catalog import AgentTemplateCatalog
from ui.services.work_item_template_store import WorkItemTemplateStore


def _create(store, *, scope='PROJECT', project_id='project-a', name='Kiểm thử API'):
    return store.create(
        scope=scope,
        project_id=project_id,
        name=name,
        description='Mô tả mẫu.',
        acceptance_criteria=['Kiểm tra phản hồi API.'],
        keywords=['api', 'test'],
        created_by='member-a',
        creator_name='Người tạo',
    )


def test_agent_catalog_returns_only_active_templates_in_visible_scope(tmp_path):
    path = tmp_path / 'templates.sqlite3'
    store = WorkItemTemplateStore(path)
    workspace = _create(store, scope='WORKSPACE', project_id=None, name='Workspace')
    project = _create(store, name='Project')
    other_project = _create(store, project_id='project-b', name='Other project')
    store.archive(
        template_id=project.template_id,
        project_id='project-a',
        editor_id='member-a',
        is_owner=False,
        expected_version=project.version,
    )
    store.close()

    candidates = AgentTemplateCatalog(path).list_visible_templates(project_id='project-a')

    assert {candidate.template_id for candidate in candidates} == {workspace.template_id}
    assert other_project.template_id not in {candidate.template_id for candidate in candidates}


def test_agent_catalog_translates_database_errors_to_port_error(tmp_path):
    path = tmp_path / 'broken.sqlite3'
    path.write_text('not a SQLite database', encoding='utf-8')

    try:
        AgentTemplateCatalog(path).list_visible_templates(project_id='project-a')
    except TemplateCatalogError:
        pass
    else:
        raise AssertionError('Expected a clear catalog error')
