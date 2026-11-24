"""Cấu hình chung cho test UI."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_project_history(monkeypatch):
    """Test UI không ghi ảnh chụp tiến độ vào kho lịch sử thật (data/…/project_history.sqlite3)."""
    monkeypatch.setenv('TASKMATE_UI_HISTORY', 'off')
