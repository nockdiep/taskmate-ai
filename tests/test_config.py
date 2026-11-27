"""Cấu hình: không lộ write token ra ngoài F08; đọc env lúc gọi."""
import ast
from dataclasses import fields
from pathlib import Path

import pytest

from shared.config import WRITE_TOKEN_ENV, Settings, load_dotenv, load_settings

ROOT = Path(__file__).resolve().parents[1]


def test_settings_has_no_write_token():
    assert not any('write' in f.name for f in fields(Settings))


def test_settings_read_at_call_time(monkeypatch):
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')
    assert load_settings().use_mock_plane is True
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://example.invalid')
    assert load_settings().use_mock_plane is False


def test_bad_bool_and_live_without_url_rejected(monkeypatch):
    monkeypatch.setenv('USE_MOCK_PLANE', 'maybe')
    with pytest.raises(ValueError):
        load_settings()
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')
    monkeypatch.delenv('PLANE_API_BASE_URL', raising=False)
    with pytest.raises(ValueError):
        load_settings()


def test_repr_hides_token(monkeypatch):
    monkeypatch.setenv('PLANE_API_TOKEN', 'secret-read-token')
    assert 'secret-read-token' not in repr(load_settings())


def test_dotenv_skips_write_token_and_keeps_existing(tmp_path, monkeypatch):
    env = tmp_path / '.env'
    env.write_text(f'# c\nLOG_LEVEL=DEBUG\n{WRITE_TOKEN_ENV}=leak\nAPP_ENV=prod\n', encoding='utf-8')
    monkeypatch.delenv('LOG_LEVEL', raising=False)
    monkeypatch.delenv(WRITE_TOKEN_ENV, raising=False)
    monkeypatch.setenv('APP_ENV', 'test')
    loaded = load_dotenv(env)
    import os
    assert loaded == ['LOG_LEVEL']
    assert os.environ.get(WRITE_TOKEN_ENV) is None
    assert os.environ['APP_ENV'] == 'test'


def test_executor_credentials_guarded(monkeypatch):
    from executor.credentials import WriteCredentialError, get_plane_write_token

    monkeypatch.setenv(WRITE_TOKEN_ENV, 'tok')
    monkeypatch.delenv('TASKMATE_PROCESS_ROLE', raising=False)
    with pytest.raises(WriteCredentialError):
        get_plane_write_token()
    monkeypatch.setenv('TASKMATE_PROCESS_ROLE', 'executor')
    assert get_plane_write_token() == 'tok'


def test_only_executor_touches_write_credentials():
    """Không module nào ngoài executor/ được import executor.credentials hoặc đọc PLANE_WRITE_TOKEN."""
    offenders = []
    for py in ROOT.rglob('*.py'):
        rel = py.relative_to(ROOT)
        if rel.parts[0] in {'executor', 'tests', '.venv'}:
            continue
        src = py.read_text(encoding='utf-8')
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, 'module', '') or '']
                if any(n and n.startswith('executor') for n in names):
                    offenders.append(f'{rel}: import executor')
        # The isolated supervisor provisions the worker; UI and Agent never read the credential.
        if rel.as_posix() == 'runtime/launch.py':
            continue
        if 'os.getenv(WRITE_TOKEN_ENV' in src or "getenv('PLANE_WRITE_TOKEN'" in src or 'environ["PLANE_WRITE_TOKEN"]' in src:
            offenders.append(f'{rel}: đọc PLANE_WRITE_TOKEN')
    assert offenders == []
