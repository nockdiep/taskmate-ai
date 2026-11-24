from __future__ import annotations

import pytest

pytest.importorskip('streamlit')

from ui.views.common import backend_mode


def test_backend_mode_defaults_to_demo(monkeypatch):
    monkeypatch.delenv('TASKMATE_UI_BACKEND', raising=False)
    monkeypatch.delenv('USE_MOCK_PLANE', raising=False)

    assert backend_mode() == 'demo'


def test_backend_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv('TASKMATE_UI_BACKEND', 'live')
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')

    with pytest.raises(ValueError, match='TASKMATE_UI_BACKEND'):
        backend_mode()


def test_backend_mode_does_not_silently_run_demo_when_plane_is_live(monkeypatch):
    monkeypatch.delenv('TASKMATE_UI_BACKEND', raising=False)
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')

    with pytest.raises(ValueError, match='backend demo'):
        backend_mode()


def test_agent_backend_accepts_explicit_live_selection(monkeypatch):
    monkeypatch.setenv('TASKMATE_UI_BACKEND', 'agent')
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')

    assert backend_mode() == 'agent'
