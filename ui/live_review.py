"""Run the local Streamlit review UI against one Plane Cloud project's READ adapter."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from uuid import UUID

from shared.config import WRITE_TOKEN_ENV, load_dotenv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-id', required=True, type=UUID)
    project = str(parser.parse_args().project_id)
    load_dotenv()
    if WRITE_TOKEN_ENV in os.environ or os.environ.get('TASKMATE_PROCESS_ROLE') == 'executor':
        parser.error('Start the READ-only UI in a shell separate from the F08 credentials')
    host = os.environ.get('PLANE_API_HOST_URL') or os.environ.get('PLANE_API_BASE_URL', '')
    if host.rstrip('/') != 'https://api.plane.so' or not os.environ.get('PLANE_WORKSPACE_SLUG'):
        parser.error('Plane Cloud base URL and PLANE_WORKSPACE_SLUG are required')
    if not (os.environ.get('PLANE_API_KEY') or os.environ.get('PLANE_API_TOKEN')):
        parser.error('A Plane READ credential is required')

    os.environ['TASKMATE_UI_BACKEND'] = 'agent'
    os.environ['TASKMATE_PLANE_MODE'] = 'live'
    os.environ['TASKMATE_PLANE_PROJECT_IDS'] = project
    os.environ.setdefault('PLANE_MCP_SERVER_VERSION', '0.1.5')
    os.environ.setdefault('TASKMATE_UI_DATA_DIR', str(Path('data/ui_live_review') / project))

    from streamlit.web import cli
    app = Path(__file__).with_name('app.py').resolve()
    cli.main(args=['run', str(app), '--server.address=127.0.0.1'])


if __name__ == '__main__':
    main()
