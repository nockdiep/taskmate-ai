"""Single-process supervisor for the isolated TaskMate web and F08 services."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import signal
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
from uuid import UUID

from shared.config import (PLANE_MCP_PIN, WRITE_TOKEN_ENV, llm_api_key_env, llm_provider_from_env, load_dotenv,
                           load_settings)

# F08 (worker ghi Plane) không giữ bất kỳ credential LLM nào, của mọi provider.
LLM_ENV_PREFIXES = ('LLM_', 'ANTHROPIC_', 'GEMINI_', 'GOOGLE_API_KEY', 'GOOGLE_GENAI_')


def executor_token(path: Path = Path('.env.executor')) -> str:
    configured = os.getenv(WRITE_TOKEN_ENV, '').strip()
    if configured:
        return configured
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        raise RuntimeError('Không đọc được .env.executor. Kiểm tra quyền đọc và mã hóa UTF-8.') from None
    values = []
    for line in lines:
        key, sep, value = line.partition('=')
        if sep and key.strip() == WRITE_TOKEN_ENV:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1].strip()
            values.append(value)
    if len(values) != 1 or not values[0]:
        raise RuntimeError('Cần đúng một dòng PLANE_WRITE_TOKEN có giá trị trong .env.executor '
                           'hoặc credential tương ứng trong môi trường launcher.')
    return values[0]


def prepare_config(project: str | None, actors_file: Path | None, port: int, *, role_source: str = 'plane') -> str:
    """Resolve both child configurations before opening stores or starting any process.
    project=None → workspace mode, chọn dự án trên UI. role_source='plane' (mặc định): phạm vi + vai trò từ Plane, không
    cần danh bạ; 'directory': danh bạ --actors-file như giai đoạn 1A. project=<uuid>: chế độ cũ, cần danh bạ."""
    from ui.agent_backend import ActorDirectory, _load_actors

    load_dotenv()
    errors = []
    try:
        token = executor_token()
    except RuntimeError as exc:
        errors.append(str(exc))
    version = os.environ.setdefault('PLANE_MCP_SERVER_VERSION', PLANE_MCP_PIN)
    if version != PLANE_MCP_PIN:
        errors.append(f'PLANE_MCP_SERVER_VERSION phải bằng phiên bản đã ghim {PLANE_MCP_PIN}')
    hosts = {v.rstrip('/') for k in ('PLANE_API_BASE_URL', 'PLANE_API_HOST_URL') if (v := os.getenv(k))}
    if hosts != {'https://api.plane.so'}:
        errors.append('PLANE_API_BASE_URL / PLANE_API_HOST_URL phải cùng trỏ tới https://api.plane.so')
    else:
        os.environ['PLANE_API_BASE_URL'] = os.environ['PLANE_API_HOST_URL'] = 'https://api.plane.so'
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', os.getenv('PLANE_WORKSPACE_SLUG', '')):
        errors.append('PLANE_WORKSPACE_SLUG thiếu hoặc sai định dạng')
    if not (os.getenv('PLANE_API_KEY') or os.getenv('PLANE_API_TOKEN') or '').strip():
        errors.append('thiếu PLANE_API_KEY / PLANE_API_TOKEN cho READ')
    try:
        key_env = llm_api_key_env(llm_provider_from_env())  # LLM_API_KEY (anthropic, mặc định) | GEMINI_API_KEY
    except ValueError as exc:
        errors.append(str(exc))
    else:
        if not os.getenv(key_env, '').strip():
            errors.append(f'thiếu {key_env} cho Agent')
    try:
        if not load_settings().llm_model.strip():
            errors.append('LLM_MODEL rỗng')
    except (KeyError, ValueError) as exc:
        # Lỗi provider/model (thông điệp cố định, không chứa key) báo nguyên văn; còn lại giữ thông điệp cũ.
        msg = str(exc)
        errors.append(msg if msg.startswith(('LLM_PROVIDER', 'LLM_MODEL'))
                      else 'kiểm tra BUSINESS_TIMEZONE và cấu hình shared trong .env')
    if role_source not in ('plane', 'directory'):
        errors.append('--role-source phải là plane hoặc directory')
    if project is None and role_source == 'plane':
        pass                                   # danh bạ không cần: discovery + project role từ Plane
    elif actors_file is None:
        errors.append('cần --actors-file (chế độ một project hoặc --role-source directory)')
    elif project is None:
        directory = ActorDirectory(actors_file)
        if directory.error or not directory.actors():
            errors.append('danh bạ --actors-file rỗng, không đọc được hoặc trùng actor/member trong cùng project')
    else:
        try:
            actors, _ = _load_actors(str(actors_file))
            if not any(a.project_id == project for a in actors):
                errors.append('danh bạ thiếu actor của project đã chọn')
        except (OSError, ValueError, TypeError, KeyError):
            errors.append('không đọc được danh bạ --actors-file hoặc sai định dạng')
    if not 1 <= port <= 65535:
        errors.append('--port nằm ngoài khoảng 1–65535')
    if not all(shutil.which(name) for name in ('node', 'npx')):
        errors.append('thiếu node hoặc npx trong PATH để chạy Plane MCP')
    if errors:
        raise RuntimeError('\n'.join(errors))
    if project is None:
        os.environ['TASKMATE_ROLE_SOURCE'] = role_source
    else:
        os.environ.pop('TASKMATE_ROLE_SOURCE', None)
    if actors_file is not None and (project is not None or role_source == 'directory'):
        os.environ['TASKMATE_UI_ACTORS_FILE'] = str(actors_file.resolve())
    else:
        os.environ.pop('TASKMATE_UI_ACTORS_FILE', None)
    return token


def child_environments(env: dict[str, str], data: Path, control: Path) -> tuple[dict, dict]:
    ui = {k: v for k, v in env.items() if k.upper() not in (WRITE_TOKEN_ENV, 'TASKMATE_PROCESS_ROLE')}
    # Redirected Windows child processes can fall back to a legacy code page (cp1252 was observed in production).
    # A Vietnamese startup/log line then raises UnicodeEncodeError before F08 publishes READY.  Set UTF-8 at process
    # creation; watch_approved.safe_console remains a second line of defence for direct/manual invocation.
    ui.update(TASKMATE_UI_DATA_DIR=str(data), TASKMATE_WORKER_CONTROL_DIR=str(control),
              PYTHONIOENCODING='utf-8')
    worker = {k: v for k, v in env.items() if not k.upper().startswith(LLM_ENV_PREFIXES)}
    worker.update(TASKMATE_PROCESS_ROLE='executor', PYTHONIOENCODING='utf-8')
    return ui, worker


def worker_status(control: Path, *, now: float | None = None) -> str:
    try:
        event = json.loads((control / 'worker.json').read_text(encoding='utf-8'))
        status = event['status']
        age = (time.time() if now is None else now) - event['at']
        if status in ('READY', 'BUSY', 'DEGRADED') and 0 <= age < (180 if status == 'BUSY' else 20):
            return status
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return 'UNAVAILABLE'


def open_launch_state(data: Path) -> tuple[sqlite3.Connection, str]:
    """Commit the approval boundary before starting children and hold an exclusive supervisor lease."""
    data.mkdir(parents=True, exist_ok=True)
    lease = sqlite3.connect(data / 'launcher-lock.sqlite3', timeout=0)
    try:
        lease.execute('BEGIN EXCLUSIVE')
        with sqlite3.connect(data / 'launcher-state.sqlite3') as state:
            state.execute('CREATE TABLE IF NOT EXISTS launch (id INTEGER PRIMARY KEY, approved_from TEXT NOT NULL)')
            state.execute('INSERT OR IGNORE INTO launch VALUES (1, ?)', (datetime.now(timezone.utc).isoformat(),))
            cutoff = state.execute('SELECT approved_from FROM launch WHERE id=1').fetchone()[0]
        state.close()
        return lease, cutoff
    except BaseException:
        lease.close()
        raise


def supervisor_active(data: Path, *, now: float | None = None, port: int | None = None) -> bool:
    """Return whether a supervisor is actively pulsing a control directory under this data root."""
    current = time.time() if now is None else now
    for control in data.glob('run-*'):
        pulse = control / 'supervisor'
        if (control / 'stop').exists():
            continue
        port_file = control / 'port'
        if port is not None and port_file.exists():
            try:
                if int(port_file.read_text(encoding='ascii')) != port:
                    continue
            except (OSError, ValueError):
                continue
        try:
            age = current - pulse.stat().st_mtime
        except OSError:
            continue
        if 0 <= age < 3:
            return True
    return False


def existing_launcher(data: Path, port: int) -> bool:
    """Only treat a lock conflict as an existing launch when its supervisor and UI are both live."""
    return supervisor_active(data, port=port) and http_ready(port)


def spawn(args: list[str], env: dict) -> subprocess.Popen:
    isolation = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
                 else {'start_new_session': True})
    return subprocess.Popen([sys.executable, '-m', *args], env=env, stdin=subprocess.DEVNULL, **isolation)


def http_ready(port: int) -> bool:
    try:
        with urlopen(f'http://127.0.0.1:{port}/_stcore/health', timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def terminate_tree(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(child.pid)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if child.poll() is None:
        child.kill()


def child_scope_args(project: str | None) -> list[str]:
    """Cùng phạm vi cho UI và F08: một project (chế độ cũ) hoặc workspace (danh bạ phiên)."""
    return ['--project-id', project] if project else ['--workspace']


def supervise(project: str | None, data: Path, control: Path, cutoff: str, port: int, *,
              token: str | None = None) -> None:
    ui_env, worker_env = child_environments(dict(os.environ), data, control)
    worker_env[WRITE_TOKEN_ENV] = token or executor_token()
    ui_env['STREAMLIT_SERVER_PORT'] = str(port)
    ui_env['STREAMLIT_SERVER_HEADLESS'] = 'true'
    if http_ready(port):
        raise RuntimeError('Đã có UI chạy trên cổng được chọn.')
    ui = worker = None
    try:
        pulse = control / 'supervisor'
        (control / 'port').write_text(str(port), encoding='ascii')
        pulse.touch()
        worker = spawn(['executor.watch_approved', *child_scope_args(project), '--data-dir', str(data),
                        '--approved-from', cutoff, '--control-dir', str(control), '--live-write'], worker_env)
        deadline = time.monotonic() + 60
        while worker_status(control) not in ('READY', 'BUSY'):
            if worker.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('F08 chưa sẵn sàng.')
            pulse.touch()
            time.sleep(0.25)
        ui = spawn(['ui.live_review', *child_scope_args(project)], ui_env)
        deadline = time.monotonic() + 30
        while not http_ready(port):
            if ui.poll() is not None or worker.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('TaskMate chưa sẵn sàng.')
            pulse.touch()
            time.sleep(0.25)
        if ui.poll() is not None or worker.poll() is not None:
            raise RuntimeError('TaskMate chưa sẵn sàng.')
        (control / 'enable').touch()
        print(f'TaskMate AI sẵn sàng tại http://127.0.0.1:{port}', flush=True)
        while ui.poll() is None and worker.poll() is None:
            pulse.touch()
            time.sleep(0.5)
        raise RuntimeError('Một tiến trình TaskMate đã dừng. Khởi động lại bằng cùng lệnh.')
    finally:
        (control / 'stop').touch()
        if ui is not None and ui.poll() is None:
            terminate_tree(ui)
        if worker is not None:
            # Preserve an in-flight write and its read-back. An interrupted claim stays fenced in SQLite.
            try:
                worker.wait(timeout=180 if (control / 'enable').exists() else 8)
            except subprocess.TimeoutExpired:
                print('F08 chưa dừng sau 180 giây. Attempt đang mở cần được đối soát.', file=sys.stderr)
                terminate_tree(worker)
                worker.wait()
        if ui is not None:
            ui.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-id', type=UUID, default=None,
                        help='chế độ cũ (một project cố định). Bỏ qua → workspace: chọn dự án trên UI')
    parser.add_argument('--port', type=int, default=8501)
    parser.add_argument('--actors-file', type=Path, default=None,
                        help='danh bạ phiên: bắt buộc với --project-id hoặc --role-source directory')
    parser.add_argument('--role-source', choices=('plane', 'directory'), default='plane',
                        help='workspace mode: nguồn vai trò TaskMate (mặc định plane: project role đã xác minh)')
    parser.add_argument('--live-write', action='store_true')
    args = parser.parse_args()
    if not args.live_write:
        parser.error('Cần --live-write để khởi động worker ghi Plane.')
    project = str(args.project_id) if args.project_id is not None else None
    try:
        token = prepare_config(project, args.actors_file, args.port, role_source=args.role_source)
    except RuntimeError as exc:
        parser.error(str(exc))
    default_dir = (f'data/ui_live_review/{project}' if project
                   else f"data/ui_live_review/workspace-{os.environ['PLANE_WORKSPACE_SLUG']}")
    data = Path(os.environ.get('TASKMATE_UI_DATA_DIR') or default_dir).resolve()
    try:
        lease, cutoff = open_launch_state(data)
    except sqlite3.OperationalError:
        if existing_launcher(data, args.port):
            print(f'TaskMate AI đã chạy tại http://127.0.0.1:{args.port}; không khởi động thêm tiến trình.', flush=True)
            return
        parser.error('Không mở được trạng thái launcher hoặc đã có launcher chạy với thư mục dữ liệu này.')
    try:
        from runtime.wiring import RequesterTrackingReviewService
        RequesterTrackingReviewService(data / 'agent_review.sqlite3').close()
        with TemporaryDirectory(prefix='run-', dir=data) as name:
            supervise(project, data, Path(name), cutoff, args.port, token=token)
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:
        parser.exit(1, f'{exc}\n')
    finally:
        lease.close()


if __name__ == '__main__':
    main()
