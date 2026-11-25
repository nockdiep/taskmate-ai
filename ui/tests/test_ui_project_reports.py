from __future__ import annotations

from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from runtime import StaticSessionDirectory, build_runtime
from shared.models import Priority
from tests.agent_doubles import ScriptedLLM
from ui.agent_backend import DEFAULT_ACTORS, AgentBackend
from ui.demo_backend import BackendError
from ui.project_reports import (
    ProjectReportDraft,
    ProjectReportStore,
    ReportError,
    build_project_report_draft,
    export_docx,
    export_pdf,
)

NOW = datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)
PROJECT = 'project-1'


def _item(*, item_id, title, state_group, due_date=None, assignees=(), state_id='state-started',
          cycle_id=None, priority=None):
    return SimpleNamespace(work_item_id=item_id, title=title, state_group=state_group, due_date=due_date,
                           assignee_ids=list(assignees), state_id=state_id, cycle_id=cycle_id,
                           priority=priority)


def _view(*, complete=True):
    items = [
        _item(item_id='wi-overdue', title='Fix overdue issue', state_group='started',
              due_date=date(2026, 11, 20), assignees=('member-1',), priority=Priority.NONE),
        _item(item_id='wi-unassigned', title='Review release notes', state_group='unstarted',
              due_date=date(2026, 11, 27)),
        _item(item_id='wi-unknown', title='Check imported item', state_group=None, state_id=None),
        _item(item_id='wi-done', title='Completed work', state_group='completed', state_id='state-done'),
    ]
    return SimpleNamespace(
        actor=SimpleNamespace(project_id=PROJECT, project_name='Plane Sandbox'),
        items=items,
        states=[('state-started', 'In Progress'), ('state-done', 'Done')],
        members={'member-1': 'An'},
        cycles=[('cycle-1', 'Sprint 1')],
        read_complete=complete,
        provenance='Plane Cloud READ',
        fetched_at=NOW,
    )


def _draft(*, project_id=PROJECT, kind='MEETING_MINUTES'):
    return ProjectReportDraft(
        report_kind=kind,
        title='Biên bản rà soát tiến độ',
        body='## Quyết định đã thống nhất\n- Chưa ghi nhận.',
        project_id=project_id,
        project_name='Plane Sandbox',
        author_id='owner-1',
        author_name='Owner',
        source_provenance='Plane Cloud READ',
        source_read_complete=False,
        source_item_count=4,
        snapshot_at=NOW,
        draft_id='draft-1',
    )


def test_report_uses_plane_facts_and_marks_incomplete_data_and_suggestions():
    draft = build_project_report_draft(_view(complete=False), report_kind='MEETING_MINUTES',
                                       author_id='owner-1', author_name='Owner', generated_at=NOW)

    assert draft.source_read_complete is False
    assert 'Work Items đọc được:** 4' in draft.body
    assert 'Fix overdue issue' in draft.body and 'wi-overdue' in draft.body
    assert 'Chưa phân loại được nhóm trạng thái: 1' in draft.body
    assert 'Chưa xếp Cycle: 4' in draft.body
    assert 'Chưa đặt: 4' in draft.body
    assert 'Rà soát 1 việc quá hạn' in draft.body
    assert 'chưa phải quyết định hay task đã được duyệt' in draft.body
    assert 'CẢNH BÁO: ít nhất một nguồn đọc chưa đầy đủ' in draft.body


def test_report_refuses_unknown_document_kind():
    with pytest.raises(ReportError, match='Loại báo cáo'):
        build_project_report_draft(_view(), report_kind='ARBITRARY', author_id='owner-1',
                                   author_name='Owner', generated_at=NOW)


def test_progress_report_is_not_mislabeled_as_meeting_minutes():
    draft = build_project_report_draft(_view(), report_kind='PROGRESS_REPORT',
                                       author_id='owner-1', author_name='Owner', generated_at=NOW)

    assert draft.title.startswith('Báo cáo tiến độ')
    assert '## 6. Nguồn và giới hạn' in draft.body
    assert '## 6. Thông tin cuộc họp' not in draft.body


def test_workload_does_not_merge_members_with_duplicate_display_names():
    view = _view()
    view.items = [
        _item(item_id='wi-1', title='Task one', state_group='started', assignees=('member-1',)),
        _item(item_id='wi-2', title='Task two', state_group='started', assignees=('member-2',)),
    ]
    view.members = {'member-1': 'Alex', 'member-2': 'Alex'}
    draft = build_project_report_draft(view, report_kind='PROGRESS_REPORT', author_id='owner-1',
                                       author_name='Owner', generated_at=NOW)

    assert 'Alex (`member-1`): 1 Work Items' in draft.body
    assert 'Alex (`member-2`): 1 Work Items' in draft.body


def test_report_requires_confirmation_and_is_project_scoped(tmp_path: Path):
    store = ProjectReportStore(tmp_path / 'reports.sqlite3')
    with pytest.raises(ReportError, match='Cần xác nhận'):
        store.save(_draft(), title='Review', body='Approved text', confirmed=False)

    saved = store.save(_draft(), title='Review', body='Edited and approved text', confirmed=True)
    assert saved.body == 'Edited and approved text'
    assert store.get_for_project(saved.report_id, PROJECT) == saved
    assert store.get_for_project(saved.report_id, 'other-project') is None
    assert store.list_for_project('other-project') == []


def test_report_exports_docx_and_unicode_pdf(tmp_path: Path):
    store = ProjectReportStore(tmp_path / 'reports.sqlite3')
    report = store.save(_draft(), title='Biên bản rà soát tiến độ', body='## Tổng quan\n- Tiến độ dự án',
                        confirmed=True)

    docx = export_docx(report)
    with ZipFile(BytesIO(docx)) as archive:
        xml = archive.read('word/document.xml').decode('utf-8')
    assert 'Biên bản rà soát tiến độ' in xml
    assert 'Tiến độ dự án' in xml

    pdf = export_pdf(report)
    assert pdf.startswith(b'%PDF-')


def test_agent_backend_saves_only_after_confirmation_and_hands_minutes_to_f02(tmp_path: Path):
    actors = DEFAULT_ACTORS
    store = ProjectReportStore(tmp_path / 'reports.sqlite3')
    sessions = StaticSessionDirectory({(actor.actor_id, actor.project_id): actor.taskmate_role for actor in actors})
    runtime = build_runtime(data_dir=tmp_path / 'runtime', llm=ScriptedLLM([]), sessions=sessions)
    backend = AgentBackend(runtime, actors, report_store=store)
    actor = actors[0]
    token = backend.login_sandbox(actor.actor_id, actor.project_id)
    backend.plane_live = True
    try:
        draft = backend.create_project_report_draft(token, 'MEETING_MINUTES')
        with pytest.raises(BackendError, match='Cần xác nhận'):
            backend.save_project_report(token, draft, title=draft.title, body=draft.body, confirmed=False)

        report = backend.save_project_report(token, draft, title=draft.title, body=draft.body, confirmed=True)
        received = []
        backend.submit_meeting = lambda received_token, text: received.append((received_token, text)) or 'F02 submitted'
        assert backend.submit_saved_report_to_f02(token, report.report_id) == 'F02 submitted'
        assert received == [(token, draft.body)]
    finally:
        backend.close()
