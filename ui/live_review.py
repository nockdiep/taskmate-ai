"""Run the local Streamlit review UI against one Plane Cloud project's READ adapter."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from uuid import UUID

from shared.config import PLANE_MCP_PIN, WRITE_TOKEN_ENV, load_ui_dotenv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--project-id', type=UUID, help='chế độ cũ: phiên gắn một project cố định')
    scope.add_argument('--workspace', action='store_true',
                       help='đăng nhập theo member rồi chọn dự án; phạm vi = danh bạ TASKMATE_UI_ACTORS_FILE')
    args = parser.parse_args()
    project = str(args.project_id) if args.project_id is not None else None
    load_ui_dotenv()
    if WRITE_TOKEN_ENV in os.environ or os.environ.get('TASKMATE_PROCESS_ROLE') == 'executor':
        parser.error('Start the READ-only UI in a shell separate from the F08 credentials')
    host = os.environ.get('PLANE_API_HOST_URL') or os.environ.get('PLANE_API_BASE_URL', '')
    if host.rstrip('/') != 'https://api.plane.so' or not os.environ.get('PLANE_WORKSPACE_SLUG'):
        parser.error('Plane Cloud base URL and PLANE_WORKSPACE_SLUG are required')
    if not (os.environ.get('PLANE_API_KEY') or os.environ.get('PLANE_API_TOKEN')):
        parser.error('A Plane READ credential is required')

    os.environ['TASKMATE_UI_BACKEND'] = 'agent'
    os.environ['TASKMATE_PLANE_MODE'] = 'live'
    os.environ.setdefault('PLANE_MCP_SERVER_VERSION', PLANE_MCP_PIN)
    if project is None:
        source = (os.environ.get('TASKMATE_ROLE_SOURCE') or 'plane').strip().lower()
        if source not in ('plane', 'directory'):
            parser.error('TASKMATE_ROLE_SOURCE phải là plane hoặc directory')
        if source == 'directory' and not os.environ.get('TASKMATE_UI_ACTORS_FILE'):
            parser.error('--workspace với TASKMATE_ROLE_SOURCE=directory cần TASKMATE_UI_ACTORS_FILE (danh bạ phiên)')
        os.environ['TASKMATE_WORKSPACE_MODE'] = '1'
        os.environ.pop('TASKMATE_PLANE_PROJECT_IDS', None)
        os.environ.setdefault('TASKMATE_UI_DATA_DIR', str(Path('data/ui_live_review')
                                                          / f"workspace-{os.environ['PLANE_WORKSPACE_SLUG']}"))
    else:
        os.environ.pop('TASKMATE_WORKSPACE_MODE', None)
        os.environ['TASKMATE_PLANE_PROJECT_IDS'] = project
        os.environ.setdefault('TASKMATE_UI_DATA_DIR', str(Path('data/ui_live_review') / project))

    from streamlit.web import cli
    app = Path(__file__).with_name('app.py').resolve()
    cli.main(args=['run', str(app), '--server.address=127.0.0.1'])


if __name__ == '__main__':
    main()
