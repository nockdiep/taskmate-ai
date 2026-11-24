"""Run the local Streamlit UI against allowlisted Plane Cloud project READ adapters."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from uuid import UUID

from shared.config import WRITE_TOKEN_ENV, load_dotenv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    project_group = parser.add_mutually_exclusive_group()
    project_group.add_argument('--project-id', type=UUID,
                               help='Tương thích chế độ một project; giới hạn allowlist vào project này.')
    project_group.add_argument('--project-ids', nargs='+', type=UUID,
                               help='Allowlist nhiều project; mỗi project vẫn cần actor mapping riêng.')
    args = parser.parse_args()
    load_dotenv()
    if WRITE_TOKEN_ENV in os.environ or os.environ.get('TASKMATE_PROCESS_ROLE') == 'executor':
        parser.error('Start the READ-only UI in a process without F08 credentials')
    host = os.environ.get('PLANE_API_HOST_URL') or os.environ.get('PLANE_API_BASE_URL', '')
    if host.rstrip('/') != 'https://api.plane.so' or not os.environ.get('PLANE_WORKSPACE_SLUG'):
        parser.error('Plane Cloud base URL and PLANE_WORKSPACE_SLUG are required')
    if not (os.environ.get('PLANE_API_KEY') or os.environ.get('PLANE_API_TOKEN')):
        parser.error('A Plane READ credential is required')

    configured_projects = [value.strip() for value in (os.environ.get('TASKMATE_PLANE_PROJECT_IDS') or '').split(',')
                           if value.strip()]
    requested_projects = ([str(args.project_id)] if args.project_id else
                          [str(project_id) for project_id in args.project_ids] if args.project_ids else [])
    if requested_projects and configured_projects and not set(requested_projects).issubset(configured_projects):
        parser.error('CLI project IDs phải nằm trong TASKMATE_PLANE_PROJECT_IDS')
    project_ids = requested_projects or configured_projects
    if not project_ids and not os.environ.get('TASKMATE_UI_ACTORS_FILE'):
        parser.error('Cần --project-id, --project-ids, TASKMATE_PLANE_PROJECT_IDS hoặc TASKMATE_UI_ACTORS_FILE '
                     'liệt kê projects')
    if len(set(project_ids)) != len(project_ids):
        parser.error('Danh sách project ID bị trùng')
    if project_ids:
        os.environ['TASKMATE_PLANE_PROJECT_IDS'] = ','.join(project_ids)
    # Không có ID ở CLI/env: AgentBackend lấy allowlist từ các project liệt kê tường minh trong danh bạ actor.

    os.environ['TASKMATE_UI_BACKEND'] = 'agent'
    os.environ['TASKMATE_PLANE_MODE'] = 'live'
    os.environ['USE_MOCK_PLANE'] = 'false'
    os.environ.setdefault('PLANE_MCP_SERVER_VERSION', '0.1.5')
    default_data_dir = Path('data/ui_live_review') / project_ids[0] if len(project_ids) == 1 \
        else Path('data/ui_live_multi')
    os.environ.setdefault('TASKMATE_UI_DATA_DIR', str(default_data_dir))

    from streamlit.web import cli
    app = Path(__file__).with_name('app.py').resolve()
    cli.main(args=['run', str(app), '--server.address=127.0.0.1'])


if __name__ == '__main__':
    main()
