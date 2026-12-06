"""Persistent SQLite storage for reusable Work Item templates."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

TemplateScope = Literal['WORKSPACE', 'PROJECT']

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_item_templates (
    template_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('WORKSPACE', 'PROJECT')),
    project_id TEXT,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance_criteria_json TEXT NOT NULL,
    keywords_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    creator_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    CHECK ((scope = 'WORKSPACE' AND project_id IS NULL) OR
           (scope = 'PROJECT' AND project_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS work_item_templates_scope
    ON work_item_templates (scope, project_id, archived_at, name);
"""

_MAX_NAME = 120
_MAX_DESCRIPTION = 8000
_MAX_CRITERIA = 30
_MAX_CRITERION = 500
_MAX_KEYWORDS = 20
_MAX_KEYWORD = 80


class TemplateStoreError(ValueError):
    """A template operation failed validation, authorization, or concurrency checks."""


@dataclass(frozen=True)
class WorkItemTemplate:
    template_id: str
    scope: TemplateScope
    project_id: str | None
    name: str
    description: str
    acceptance_criteria: tuple[str, ...]
    keywords: tuple[str, ...]
    created_by: str
    creator_name: str
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    version: int


def template_store_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / 'work_item_templates.sqlite3'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _clean_fields(name: str, description: str, acceptance_criteria: list[str] | tuple[str, ...],
                  keywords: list[str] | tuple[str, ...]) -> tuple[str, str, tuple[str, ...], tuple[str, ...]]:
    name = name.strip()
    description = description.strip()
    criteria = tuple(dict.fromkeys(item.strip() for item in acceptance_criteria if item.strip()))
    clean_keywords = tuple(dict.fromkeys(item.strip() for item in keywords if item.strip()))

    if not name:
        raise TemplateStoreError('Tên template là bắt buộc.')
    if len(name) > _MAX_NAME:
        raise TemplateStoreError(f'Tên template không được vượt quá {_MAX_NAME} ký tự.')
    if len(description) > _MAX_DESCRIPTION:
        raise TemplateStoreError(f'Mô tả không được vượt quá {_MAX_DESCRIPTION} ký tự.')
    if not description and not criteria:
        raise TemplateStoreError('Hãy nhập mô tả hoặc ít nhất một tiêu chí nghiệm thu.')
    if len(criteria) > _MAX_CRITERIA:
        raise TemplateStoreError(f'Tối đa {_MAX_CRITERIA} tiêu chí nghiệm thu.')
    if any(len(item) > _MAX_CRITERION for item in criteria):
        raise TemplateStoreError(f'Mỗi tiêu chí không được vượt quá {_MAX_CRITERION} ký tự.')
    if len(clean_keywords) > _MAX_KEYWORDS:
        raise TemplateStoreError(f'Tối đa {_MAX_KEYWORDS} từ khóa.')
    if any(len(item) > _MAX_KEYWORD for item in clean_keywords):
        raise TemplateStoreError(f'Mỗi từ khóa không được vượt quá {_MAX_KEYWORD} ký tự.')
    return name, description, criteria, clean_keywords


def _record(row: tuple) -> WorkItemTemplate:
    return WorkItemTemplate(
        template_id=row[0], scope=row[1], project_id=row[2], name=row[3], description=row[4],
        acceptance_criteria=tuple(json.loads(row[5])), keywords=tuple(json.loads(row[6])),
        created_by=row[7], creator_name=row[8], created_at=datetime.fromisoformat(row[9]),
        updated_at=datetime.fromisoformat(row[10]),
        archived_at=_datetime(row[11]), version=row[12],
    )


class WorkItemTemplateStore:
    """Shared template catalog; project-scoped rows are only returned for the requested project."""

    _COLUMNS = ('template_id, scope, project_id, name, description, acceptance_criteria_json, keywords_json, '
                'created_by, creator_name, created_at, updated_at, archived_at, version')

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._conn.row_factory = None
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ':memory:':
                self._conn.execute('PRAGMA journal_mode=WAL')
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def list_visible(self, project_id: str, *, include_archived: bool = False) -> list[WorkItemTemplate]:
        if not project_id:
            raise TemplateStoreError('Cần chọn project để xem template.')
        archive_filter = '' if include_archived else 'AND archived_at IS NULL'
        with self._lock:
            rows = self._conn.execute(
                f'SELECT {self._COLUMNS} FROM work_item_templates '
                f'WHERE (scope = ? OR (scope = ? AND project_id = ?)) {archive_filter} '
                'ORDER BY CASE scope WHEN ? THEN 0 ELSE 1 END, lower(name), created_at',
                ('WORKSPACE', 'PROJECT', project_id, 'WORKSPACE'),
            ).fetchall()
        return [_record(row) for row in rows]

    def get_visible(self, template_id: str, project_id: str, *, include_archived: bool = False
                    ) -> WorkItemTemplate | None:
        archive_filter = '' if include_archived else 'AND archived_at IS NULL'
        with self._lock:
            row = self._conn.execute(
                f'SELECT {self._COLUMNS} FROM work_item_templates '
                f'WHERE template_id = ? AND (scope = ? OR (scope = ? AND project_id = ?)) {archive_filter}',
                (template_id, 'WORKSPACE', 'PROJECT', project_id),
            ).fetchone()
        return _record(row) if row else None

    def create(self, *, scope: TemplateScope, project_id: str | None, name: str, description: str,
               acceptance_criteria: list[str] | tuple[str, ...], keywords: list[str] | tuple[str, ...],
               created_by: str, creator_name: str) -> WorkItemTemplate:
        if scope not in ('WORKSPACE', 'PROJECT') or (scope == 'PROJECT') != bool(project_id):
            raise TemplateStoreError('Phạm vi template không hợp lệ.')
        if not created_by:
            raise TemplateStoreError('Không xác định được người tạo từ phiên đăng nhập.')
        name, description, criteria, clean_keywords = _clean_fields(
            name, description, acceptance_criteria, keywords)
        template_id, now = str(uuid.uuid4()), _now()
        values = (
            template_id, scope, project_id, name, description, json.dumps(criteria, ensure_ascii=False),
            json.dumps(clean_keywords, ensure_ascii=False), created_by, creator_name.strip() or created_by,
            now, now, None, 1,
        )
        with self._lock, self._conn:
            self._conn.execute(
                f'INSERT INTO work_item_templates ({self._COLUMNS}) VALUES ({",".join("?" for _ in values)})',
                values,
            )
        item = self.get_visible(template_id, project_id or '__workspace__')
        if item is None:
            raise RuntimeError('Template vừa tạo không thể đọc lại.')
        return item

    def update(self, *, template_id: str, project_id: str, editor_id: str, is_owner: bool,
               expected_version: int, name: str, description: str,
               acceptance_criteria: list[str] | tuple[str, ...], keywords: list[str] | tuple[str, ...]
               ) -> WorkItemTemplate:
        name, description, criteria, clean_keywords = _clean_fields(
            name, description, acceptance_criteria, keywords)
        item = self._editable(template_id, project_id, editor_id, is_owner, expected_version)
        now = _now()
        with self._lock, self._conn:
            changed = self._conn.execute(
                'UPDATE work_item_templates SET name=?, description=?, acceptance_criteria_json=?, keywords_json=?, '
                'updated_at=?, version=version+1 WHERE template_id=? AND version=? AND archived_at IS NULL',
                (name, description, json.dumps(criteria, ensure_ascii=False),
                 json.dumps(clean_keywords, ensure_ascii=False), now, item.template_id, expected_version),
            ).rowcount
        if not changed:
            raise TemplateStoreError('Template đã được thay đổi ở phiên khác. Hãy tải lại trước khi lưu.')
        updated = self.get_visible(template_id, project_id)
        if updated is None:
            raise RuntimeError('Template vừa cập nhật không thể đọc lại.')
        return updated

    def archive(self, *, template_id: str, project_id: str, editor_id: str, is_owner: bool,
                expected_version: int) -> WorkItemTemplate:
        item = self._editable(template_id, project_id, editor_id, is_owner, expected_version)
        now = _now()
        with self._lock, self._conn:
            changed = self._conn.execute(
                'UPDATE work_item_templates SET archived_at=?, updated_at=?, version=version+1 '
                'WHERE template_id=? AND version=? AND archived_at IS NULL',
                (now, now, item.template_id, expected_version),
            ).rowcount
        if not changed:
            raise TemplateStoreError('Template đã được thay đổi ở phiên khác. Hãy tải lại trước khi thử lại.')
        archived = self.get_visible(template_id, project_id, include_archived=True)
        if archived is None:
            raise RuntimeError('Template vừa lưu trữ không thể đọc lại.')
        return archived

    def restore(self, *, template_id: str, project_id: str, editor_id: str, is_owner: bool,
                expected_version: int) -> WorkItemTemplate:
        item = self._editable(template_id, project_id, editor_id, is_owner, expected_version,
                              include_archived=True)
        if item.archived_at is None:
            raise TemplateStoreError('Template này chưa được lưu trữ.')
        now = _now()
        with self._lock, self._conn:
            changed = self._conn.execute(
                'UPDATE work_item_templates SET archived_at=NULL, updated_at=?, version=version+1 '
                'WHERE template_id=? AND version=? AND archived_at IS NOT NULL',
                (now, item.template_id, expected_version),
            ).rowcount
        if not changed:
            raise TemplateStoreError('Template đã được thay đổi ở phiên khác. Hãy tải lại trước khi thử lại.')
        restored = self.get_visible(template_id, project_id)
        if restored is None:
            raise RuntimeError('Template vừa khôi phục không thể đọc lại.')
        return restored

    def _editable(self, template_id: str, project_id: str, editor_id: str, is_owner: bool,
                  expected_version: int, *, include_archived: bool = False) -> WorkItemTemplate:
        item = self.get_visible(template_id, project_id, include_archived=include_archived)
        if item is None:
            raise TemplateStoreError('Không tìm thấy template trong phạm vi project hiện tại.')
        if item.version != expected_version:
            raise TemplateStoreError('Template đã được thay đổi ở phiên khác. Hãy tải lại trước khi tiếp tục.')
        if item.created_by != editor_id and not is_owner:
            raise TemplateStoreError('Chỉ người tạo hoặc Owner mới được quản lý template này.')
        return item
