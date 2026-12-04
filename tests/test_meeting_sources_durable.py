"""MeetingSourceStore lưu bền (SQLite): còn sau restart, bất biến (không ghi đè bằng chứng), nguồn thiếu → fail closed."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from runtime.wiring import MeetingSourceStore

P, OTHER = 'proj-a', 'proj-b'


def _action(project_id, *refs):
    return SimpleNamespace(project_id=project_id,
                           evidence_refs=[SimpleNamespace(kind='MEETING_SPAN', source_id=r) for r in refs])


def test_sources_survive_restart_and_stay_project_scoped(tmp_path):
    path = tmp_path / 'meeting_sources.sqlite3'
    first = MeetingSourceStore(path)
    first.register(project_id=P, source_ref='m-1', meeting_text='Biên bản A')
    first.close()
    again = MeetingSourceStore(path)
    try:
        assert again.sources_for(_action(P, 'm-1', 'm-missing')) == {'m-1': 'Biên bản A'}
        assert again.sources_for(_action(OTHER, 'm-1')) == {}          # khác project → không trả
    finally:
        again.close()


def test_same_ref_different_text_is_rejected_across_instances(tmp_path):
    path = tmp_path / 'meeting_sources.sqlite3'
    a, b = MeetingSourceStore(path), MeetingSourceStore(path)        # hai process cùng data dir
    try:
        a.register(project_id=P, source_ref='m-1', meeting_text='Biên bản A')
        b.register(project_id=P, source_ref='m-1', meeting_text='Biên bản A')   # cùng nội dung: idempotent
        with pytest.raises(ValueError):
            b.register(project_id=P, source_ref='m-1', meeting_text='Biên bản đã sửa')
        assert b.sources_for(_action(P, 'm-1')) == {'m-1': 'Biên bản A'}
    finally:
        a.close()
        b.close()


def test_in_memory_mode_unchanged():
    store = MeetingSourceStore()
    store.register(project_id=P, source_ref='m-1', meeting_text='x')
    assert store.sources_for(_action(P, 'm-1')) == {'m-1': 'x'}
    store.close()
