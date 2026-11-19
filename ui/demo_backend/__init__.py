"""Backend sandbox cho UI demo (Nhánh 4). Không import Streamlit — test được bằng pytest.

MÔ PHỎNG cho demo, KHÔNG phải xác thực/RBAC production.
"""
from .fixtures import DEFAULT_FIXTURE_PATH, DemoFixture, load_fixture
from .service import (
    ActionView,
    BackendError,
    DemoBackend,
    LoginOption,
    ResetScope,
    ResultView,
    ReviewView,
    can_reset_sandbox,
    request_fingerprint,
    role_satisfies,
)
from .session import ActorContext, SandboxSessionStore

__all__ = [
    'DEFAULT_FIXTURE_PATH', 'DemoFixture', 'load_fixture',
    'ActionView', 'BackendError', 'DemoBackend', 'LoginOption', 'ResetScope', 'ResultView', 'ReviewView', 'can_reset_sandbox', 'request_fingerprint', 'role_satisfies',
    'ActorContext', 'SandboxSessionStore',
]
