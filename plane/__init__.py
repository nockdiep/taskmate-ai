"""Plane READ adapters (WI-07). Chỉ READ — không có WRITE tool, không có PLANE_WRITE_TOKEN.

`PlaneMCPReadAdapter` hiện thực PlaneReadPort của WI-09 (agent/ports.py). `PlaneMockAdapter` là MOCK offline,
không phải bằng chứng Gate. Không import package `executor` từ đây (tests/test_config.py kiểm tra).
"""
from plane.mcp_read_adapter import (
    READ_TOOL_ALLOWLIST,
    AllowlistedSession,
    PlaneMCPReadAdapter,
    PlaneReadError,
    ToolNotAllowedError,
)
from plane.mock_adapter import MOCK_MODES, MockMode, PlaneMockAdapter

__all__ = [
    'READ_TOOL_ALLOWLIST', 'AllowlistedSession', 'PlaneMCPReadAdapter', 'PlaneReadError', 'ToolNotAllowedError',
    'PlaneMockAdapter', 'MockMode', 'MOCK_MODES',
]
