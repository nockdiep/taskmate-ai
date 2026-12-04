"""Launch the Agent UI with the offline F08 adapter: python -m executor.mock_ui."""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from executor.agent_port import F08Executor
from executor.store import ExecutorStore
from executor.write_adapter import MockPlaneWriteAdapter
from runtime import FreshPlaneRead
from shared.config import load_dotenv, load_settings
from ui.agent_backend import AgentBackend


def mock_runtime_hook():
    if (os.getenv('TASKMATE_PLANE_MODE') or 'mock').strip().lower() != 'mock' or not load_settings().use_mock_plane:
        raise ValueError('F08 offline cần USE_MOCK_PLANE=true và TASKMATE_PLANE_MODE=mock')
    data = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
    data.mkdir(parents=True, exist_ok=True)
    plane = MockPlaneWriteAdapter('read-back', id_factory=lambda: str(uuid.uuid4()))
    store = ExecutorStore(data / 'executor_ui_mock.sqlite3')

    def factory(revalidator):
        return F08Executor(store=store, write_adapter=plane, read_adapter=plane.read_adapter,
                           revalidate=revalidator.revalidate_approved_action, now=lambda: datetime.now(timezone.utc))

    return {'plane': FreshPlaneRead(plane.read_adapter), 'executor_factory': factory, 'close': store.close,
            'audit_events': store.list_audit_events, 'write_label': 'F08 thật → Plane MOCK (read-back)'}


def main():
    from streamlit.web import cli

    load_dotenv()
    os.environ['TASKMATE_UI_BACKEND'] = 'agent'
    AgentBackend.set_runtime_hook(mock_runtime_hook)
    app = Path(__file__).resolve().parents[1] / 'ui' / 'app.py'
    cli.main(args=['run', str(app), *sys.argv[1:]])


if __name__ == '__main__':
    main()
