"""Backend sandbox cho UI demo (Nhánh 4). Không import Streamlit — test được bằng pytest.

MÔ PHỎNG cho demo, KHÔNG phải xác thực/RBAC production.
"""
from .fixtures import DEFAULT_FIXTURE_PATH, DemoFixture, load_fixture
from .service import (
    ActionView,
    BackendError,
    DemoBackend,
    LoginOption,
    ResultView,
    ReviewView,
    role_satisfies,
)
from .session import ActorContext, SandboxSessionStore

__all__ = [
    'DEFAULT_FIXTURE_PATH', 'DemoFixture', 'load_fixture',
    'ActionView', 'BackendError', 'DemoBackend', 'LoginOption', 'ResultView', 'ReviewView', 'role_satisfies',
    'ActorContext', 'SandboxSessionStore',
]
