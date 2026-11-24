from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

from ui import live_review


PROJECT_ONE = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
PROJECT_TWO = '8e609f62-a4ab-4945-b48b-02440cfa0145'


def test_live_review_supports_multiple_allowlisted_projects(monkeypatch):
    captured = {}
    monkeypatch.setattr(live_review, 'load_dotenv', lambda: None)
    monkeypatch.setattr(sys, 'argv', ['ui.live_review', '--project-ids', PROJECT_ONE, PROJECT_TWO])
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', f'{PROJECT_ONE},{PROJECT_TWO}')
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://api.plane.so')
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'example')
    monkeypatch.setenv('PLANE_API_TOKEN', 'read-token-test-only')
    monkeypatch.delenv('PLANE_API_KEY', raising=False)
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    monkeypatch.delenv('TASKMATE_PROCESS_ROLE', raising=False)
    monkeypatch.delenv('TASKMATE_UI_DATA_DIR', raising=False)

    import streamlit.web.cli

    monkeypatch.setattr(streamlit.web.cli, 'main', lambda args: captured.update(args=args))
    with patch.dict(live_review.os.environ):
        live_review.main()

        assert f'{PROJECT_ONE},{PROJECT_TWO}' == live_review.os.environ['TASKMATE_PLANE_PROJECT_IDS']
        assert live_review.os.environ['TASKMATE_UI_DATA_DIR'] == 'data\\ui_live_multi'
        assert captured['args'][-1] == '--server.address=127.0.0.1'


def test_live_review_rejects_projects_outside_configured_allowlist(monkeypatch):
    monkeypatch.setattr(live_review, 'load_dotenv', lambda: None)
    monkeypatch.setattr(sys, 'argv', ['ui.live_review', '--project-ids', PROJECT_ONE, PROJECT_TWO])
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', PROJECT_ONE)
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://api.plane.so')
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'example')
    monkeypatch.setenv('PLANE_API_TOKEN', 'read-token-test-only')
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    monkeypatch.delenv('TASKMATE_PROCESS_ROLE', raising=False)

    with pytest.raises(SystemExit) as exc:
        live_review.main()
    assert exc.value.code == 2
