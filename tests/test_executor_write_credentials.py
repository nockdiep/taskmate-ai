"""Live WRITE (F08) bắt buộc PLANE_WRITE_TOKEN riêng — không bao giờ fallback sang token READ.

Không gọi mạng: PlaneWriteAdapter chỉ được dựng (không gửi request); PlaneMCPReadAdapter.connect bị thay bằng sentinel.
"""
from __future__ import annotations

import pytest

from executor import run_approved as cli
from executor.credentials import WriteCredentialError, get_plane_write_config
from executor.write_adapter import PlaneWriteAdapter
from runtime.wiring import RequesterTrackingReviewService

READ_VALUE = 'read-token-value-must-not-be-used'
WRITE_VALUE = 'write-token-value'
P = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'


@pytest.fixture
def f08_env(monkeypatch):
    """Process F08 với cấu hình giống .env sandbox: USE_MOCK_PLANE=true + token READ, chưa có PLANE_WRITE_TOKEN."""
    monkeypatch.setenv('TASKMATE_PROCESS_ROLE', 'executor')
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'ws')
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://plane.invalid')
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')
    monkeypatch.setenv('PLANE_ALLOW_TOKEN_FALLBACK', '1')     # cờ fallback cũ không còn tác dụng
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    monkeypatch.delenv('PLANE_API_TOKEN', raising=False)
    monkeypatch.delenv('PLANE_API_KEY', raising=False)
    return monkeypatch


@pytest.mark.parametrize('write_value', [None, '', '   '])
def test_missing_or_empty_write_token_fails_closed(f08_env, write_value):
    if write_value is not None:
        f08_env.setenv('PLANE_WRITE_TOKEN', write_value)
    for build in (get_plane_write_config, PlaneWriteAdapter.from_env):
        with pytest.raises(WriteCredentialError, match='PLANE_WRITE_TOKEN'):
            build()


@pytest.mark.parametrize('read_env', ['PLANE_API_TOKEN', 'PLANE_API_KEY'])
def test_read_token_only_is_never_used_for_write(f08_env, read_env):
    f08_env.setenv(read_env, READ_VALUE)
    for build in (get_plane_write_config, PlaneWriteAdapter.from_env):
        with pytest.raises(WriteCredentialError) as exc:
            build()
        assert READ_VALUE not in str(exc.value)


def test_valid_write_token_is_used_and_never_printed(f08_env):
    f08_env.setenv('PLANE_API_TOKEN', READ_VALUE)
    f08_env.setenv('PLANE_WRITE_TOKEN', WRITE_VALUE)
    cfg = get_plane_write_config()
    assert (cfg.token, cfg.token_source) == (WRITE_VALUE, 'PLANE_WRITE_TOKEN')
    adapter = PlaneWriteAdapter.from_env()
    assert adapter.token_source == 'PLANE_WRITE_TOKEN'
    assert WRITE_VALUE not in repr(cfg) + repr(adapter) and READ_VALUE not in repr(cfg) + repr(adapter)


class _Connected(Exception):
    pass


@pytest.fixture
def ui_data(tmp_path, f08_env):
    RequesterTrackingReviewService(tmp_path / 'agent_review.sqlite3').close()
    f08_env.setattr('shared.config.load_dotenv', lambda *a, **k: [])
    calls = []

    def connect(*a, **k):
        calls.append(k)
        raise _Connected()
    f08_env.setattr('plane.mcp_read_adapter.PlaneMCPReadAdapter.connect', connect)
    return tmp_path, calls


@pytest.mark.parametrize('read_env', [None, 'PLANE_API_TOKEN', 'PLANE_API_KEY'])
def test_cli_live_write_refuses_before_connect_or_store_without_write_token(ui_data, f08_env, read_env, capsys):
    data, calls = ui_data
    if read_env:
        f08_env.setenv(read_env, READ_VALUE)
    with pytest.raises(SystemExit) as exc:
        cli.main(['--project-id', P, '--data-dir', str(data), '--live-write'])
    assert exc.value.code == 2
    assert calls == []                                                   # chưa kết nối Plane READ
    assert not (data / 'executor.sqlite3').exists() and not (data / 'trace.sqlite3').exists()
    err = capsys.readouterr().err
    assert 'PLANE_WRITE_TOKEN' in err and READ_VALUE not in err


def test_cli_live_write_with_write_token_passes_credential_gate(ui_data, f08_env):
    data, calls = ui_data
    f08_env.setenv('PLANE_API_TOKEN', READ_VALUE)
    f08_env.setenv('PLANE_WRITE_TOKEN', WRITE_VALUE)
    with pytest.raises(_Connected):                                      # dừng ở bước kết nối READ (sentinel)
        cli.main(['--project-id', P, '--data-dir', str(data), '--live-write'])
    assert calls == [{'allowed_project_ids': [P]}]
