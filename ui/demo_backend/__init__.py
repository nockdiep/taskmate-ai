"""Backend sandbox cho UI demo (Nhánh 4). Không import Streamlit — test được bằng pytest.

MÔ PHỎNG cho demo, KHÔNG phải xác thực/RBAC production. Agent/F03/F07/F08/Plane là mock trong ui/services.
"""
from .fixtures import DEFAULT_FIXTURE_PATH, DemoFixture, load_fixture
from .service import (
    ActionView,
    BackendError,
    ClarificationView,
    DemoBackend,
    EditOptions,
    LoginOption,
    RecommendationView,
    ResetScope,
    ResultView,
    ReviewGroup,
    ReviewView,
    WorkItemsView,
    WorkspaceSessionSummary,
    can_reset_sandbox,
    request_fingerprint,
    role_satisfies,
)
from .session import ActorContext, SandboxSessionStore
from .trace_view import TraceView

__all__ = [
    'DEFAULT_FIXTURE_PATH', 'DemoFixture', 'load_fixture',
    'ActionView', 'BackendError', 'ClarificationView', 'DemoBackend', 'EditOptions', 'LoginOption',
    'RecommendationView', 'ResetScope', 'ResultView', 'ReviewGroup', 'ReviewView', 'WorkItemsView', 'WorkspaceSessionSummary',
    'can_reset_sandbox',
    'request_fingerprint', 'role_satisfies',
    'ActorContext', 'SandboxSessionStore', 'TraceView',
]
