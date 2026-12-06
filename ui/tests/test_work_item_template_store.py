from __future__ import annotations

import pytest

from ui.services.work_item_template_store import TemplateStoreError, WorkItemTemplateStore


@pytest.fixture
def store(tmp_path):
    value = WorkItemTemplateStore(tmp_path / 'templates.sqlite3')
    yield value
    value.close()


def _create(store, *, scope='PROJECT', project_id='project-a', creator='member-a'):
    return store.create(
        scope=scope, project_id=project_id, name='Kiểm thử API',
        description='Kiểm tra hành vi của API.', acceptance_criteria=['Trả về đúng status code.'],
        keywords=['api', 'test'], created_by=creator, creator_name='Người tạo',
    )


def test_templates_are_visible_only_in_their_scope(store):
    workspace = _create(store, scope='WORKSPACE', project_id=None)
    project = _create(store, project_id='project-a')
    other_project = _create(store, project_id='project-b')

    assert {item.template_id for item in store.list_visible('project-a')} == {
        workspace.template_id, project.template_id,
    }
    assert {item.template_id for item in store.list_visible('project-b')} == {
        workspace.template_id, other_project.template_id,
    }
    assert store.get_visible(project.template_id, 'project-b') is None


def test_creator_or_owner_can_manage_and_other_members_are_denied(store):
    item = _create(store)

    with pytest.raises(TemplateStoreError, match='người tạo hoặc Owner'):
        store.update(
            template_id=item.template_id, project_id='project-a', editor_id='member-b', is_owner=False,
            expected_version=item.version, name='Tên khác', description=item.description,
            acceptance_criteria=item.acceptance_criteria, keywords=item.keywords,
        )

    updated = store.update(
        template_id=item.template_id, project_id='project-a', editor_id='owner', is_owner=True,
        expected_version=item.version, name='Kiểm thử API v2', description=item.description,
        acceptance_criteria=['Kiểm tra phản hồi hợp lệ.'], keywords=['api'],
    )
    assert updated.name == 'Kiểm thử API v2'
    assert updated.version == item.version + 1


def test_archive_is_soft_and_can_be_restored(store):
    item = _create(store)
    archived = store.archive(
        template_id=item.template_id, project_id='project-a', editor_id='member-a', is_owner=False,
        expected_version=item.version,
    )

    assert archived.archived_at is not None
    assert store.list_visible('project-a') == []
    assert store.list_visible('project-a', include_archived=True) == [archived]

    restored = store.restore(
        template_id=item.template_id, project_id='project-a', editor_id='owner', is_owner=True,
        expected_version=archived.version,
    )
    assert restored.archived_at is None
    assert restored.version == archived.version + 1


def test_stale_version_and_empty_templates_are_rejected(store):
    item = _create(store)
    with pytest.raises(TemplateStoreError, match='đã được thay đổi'):
        store.archive(
            template_id=item.template_id, project_id='project-a', editor_id='member-a', is_owner=False,
            expected_version=item.version + 1,
        )

    with pytest.raises(TemplateStoreError, match='mô tả hoặc ít nhất một tiêu chí'):
        store.create(
            scope='WORKSPACE', project_id=None, name='Rỗng', description='',
            acceptance_criteria=[], keywords=[], created_by='member-a', creator_name='Người tạo',
        )
