import json
from pathlib import Path
import sqlite3

import pytest

from runtime import launch


def test_fresh_terminal_resolves_both_children_from_files(monkeypatch, tmp_path):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    actors = tmp_path / 'actors.json'
    actors.write_text(json.dumps({'actors': [dict(actor_id='owner', display_name='Owner', project_id='proj',
                                                 plane_member_id='member', taskmate_role='OWNER')]}))
    (tmp_path / '.env').write_text('PLANE_API_HOST_URL=https://api.plane.so\nPLANE_API_TOKEN=read-test\n'
                                  'PLANE_WORKSPACE_SLUG=test\nLLM_API_KEY=llm-test\n')
    (tmp_path / '.env.executor').write_text('PLANE_WRITE_TOKEN=write-test')
    monkeypatch.setattr(launch.shutil, 'which', lambda name: name)
    with patch.dict(launch.os.environ, {}, clear=True):
        token = launch.prepare_config('proj', actors, 8501)
        ui, worker = launch.child_environments(dict(launch.os.environ), tmp_path, tmp_path)
        assert token == 'write-test' and 'PLANE_WRITE_TOKEN' not in ui
        assert 'LLM_API_KEY' not in worker and worker['TASKMATE_PROCESS_ROLE'] == 'executor'
        assert ui['PYTHONIOENCODING'] == worker['PYTHONIOENCODING'] == 'utf-8'
        for env in (ui, worker):
            assert env['PLANE_MCP_SERVER_VERSION'] == '0.1.5'
            assert env['PLANE_API_BASE_URL'] == 'https://api.plane.so'
            assert env['TASKMATE_UI_ACTORS_FILE'] == str(actors)
        launch.os.environ['PLANE_MCP_SERVER_VERSION'] = 'latest'
        with pytest.raises(RuntimeError, match='0.1.5'):
            launch.prepare_config('proj', actors, 8501)


def test_executor_file_is_private_to_worker_environment(tmp_path, monkeypatch):
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    path = tmp_path / '.env.executor'
    for content in (None, 'PLANE_WRITE_TOKEN=', 'PLANE_WRITE_TOKEN=test1\nPLANE_WRITE_TOKEN=test2'):
        if content is not None:
            path.write_text(content)
        with pytest.raises(RuntimeError, match='PLANE_WRITE_TOKEN') as err:
            launch.executor_token(path)
        assert 'test1' not in str(err.value)
    path.write_text('PLANE_WRITE_TOKEN="unit=test"\n', encoding='utf-8-sig')
    assert launch.executor_token(path) == 'unit=test'
    assert 'PLANE_WRITE_TOKEN' not in launch.os.environ
    monkeypatch.setenv('PLANE_WRITE_TOKEN', 'preconfigured')
    assert launch.executor_token(path) == 'preconfigured'


def test_restart_keeps_approval_boundary_and_live_supervisor_is_exclusive(tmp_path):
    lease, cutoff = launch.open_launch_state(tmp_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            launch.open_launch_state(tmp_path)
    finally:
        lease.close()
    lease, recovered = launch.open_launch_state(tmp_path)
    lease.close()
    assert recovered == cutoff


def test_existing_launcher_requires_fresh_supervisor_and_healthy_ui(tmp_path, monkeypatch):
    control = tmp_path / 'run-active'
    control.mkdir()
    pulse = control / 'supervisor'
    pulse.touch()
    (control / 'port').write_text('8501', encoding='ascii')
    monkeypatch.setattr(launch, 'http_ready', lambda _port: True)

    assert launch.supervisor_active(tmp_path)
    assert launch.existing_launcher(tmp_path, 8501)
    assert not launch.existing_launcher(tmp_path, 8502)
    assert not launch.supervisor_active(tmp_path, now=pulse.stat().st_mtime + 3)

    (control / 'stop').touch()
    assert not launch.supervisor_active(tmp_path)


def test_main_reuses_accessible_existing_launcher(monkeypatch, tmp_path, capsys):
    def locked_state(_data):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(launch.sys, 'argv', ['launch.py', '--live-write', '--port', '8501'])
    monkeypatch.setattr(launch, 'prepare_config', lambda *_args, **_kwargs: 'token')
    monkeypatch.setattr(launch, 'open_launch_state', locked_state)
    monkeypatch.setattr(launch, 'existing_launcher', lambda _data, port: port == 8501)
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'test')

    launch.main()

    assert 'TaskMate AI đã chạy tại http://127.0.0.1:8501' in capsys.readouterr().out


def test_supervisor_isolates_credentials_gates_worker_and_stops_children(monkeypatch, tmp_path):
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / '.env.executor').write_text('PLANE_WRITE_TOKEN=test-write', encoding='utf-8')
    monkeypatch.setenv('PLANE_API_KEY', 'test-read')
    monkeypatch.setenv('LLM_API_KEY', 'test-llm')
    monkeypatch.setenv('TASKMATE_PROCESS_ROLE', 'executor')
    calls = []

    class Child:
        def __init__(self, service):
            self.service = service
            self.done = False

        def poll(self):
            if self.done:
                return 0
            if self.service == 'ui.live_review' and (tmp_path / 'enable').exists():
                return 1
            return None

        def wait(self, timeout=None):
            assert (tmp_path / 'stop').exists()
            self.done = True
            calls.append((self.service, 'wait'))
            return 0

    def spawn(args, env):
        service = args[0]
        assert not (tmp_path / 'enable').exists()
        if service.startswith('executor.'):
            assert env['PLANE_WRITE_TOKEN'] == 'test-write' and 'LLM_API_KEY' not in env
            (tmp_path / 'worker.json').write_text(json.dumps({'status': 'READY', 'at': launch.time.time()}))
        else:
            assert 'PLANE_WRITE_TOKEN' not in env and 'TASKMATE_PROCESS_ROLE' not in env
            assert env['PLANE_API_KEY'] == 'test-read' and env['LLM_API_KEY'] == 'test-llm'
        calls.append((service, 'spawn'))
        return Child(service)

    readiness = iter([False, True])
    monkeypatch.setattr(launch, 'http_ready', lambda _port: next(readiness))
    monkeypatch.setattr(launch, 'spawn', spawn)
    with pytest.raises(RuntimeError, match='tiến trình'):
        launch.supervise('test-project', tmp_path, tmp_path, 'test-cutoff', 8501)
    assert calls == [('executor.watch_approved', 'spawn'), ('ui.live_review', 'spawn'),
                     ('executor.watch_approved', 'wait'), ('ui.live_review', 'wait')]
    assert launch.worker_status(Path(tmp_path), now=launch.time.time() + 60) == 'UNAVAILABLE'
