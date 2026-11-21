"""F08 Executor — process cô lập, nơi DUY NHẤT được ghi Plane (Q02, D05).

Agent/UI/F03/plane không được import package này (tests/test_config.py quét repo để chặn).
"""
from executor.store import (
    ClaimRejectedError,
    DuplicateExecutionError,
    ExecutionClaim,
    ExecutorStore,
    StoreError,
    TraceContext,
)
from executor.service import (
    ExecutionOutcome,
    GuardResult,
    PlaneReadAdapter,
    check_pre_write,
    compute_work_item_fingerprint,
    TrustedStateMissing,
    baseline_approval_checks,
    execute_approved_action,
    new_trace_context,
    read_back,
    reconcile_attempt,
    reconcile_execution,
    reconcile_unknown,
)
from executor.write_adapter import (
    MOCK_WRITE_MODES,
    MockPlaneWriteAdapter,
    MockWriteMode,
    PlaneWriteAdapter,
    WriteResult,
    readback_mismatches,
)

__all__ = [
    'MOCK_WRITE_MODES', 'MockPlaneWriteAdapter', 'MockWriteMode', 'PlaneWriteAdapter', 'WriteResult',
    'readback_mismatches', 'ClaimRejectedError', 'DuplicateExecutionError', 'ExecutionClaim', 'ExecutorStore',
    'StoreError', 'TraceContext',
    'ExecutionOutcome', 'GuardResult', 'PlaneReadAdapter', 'check_pre_write', 'compute_work_item_fingerprint',
    'TrustedStateMissing', 'baseline_approval_checks', 'execute_approved_action', 'new_trace_context', 'read_back', 'reconcile_attempt',
    'reconcile_execution', 'reconcile_unknown',
]
