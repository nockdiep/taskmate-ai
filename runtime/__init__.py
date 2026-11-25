"""WI-22 — composition root nối Agent (LangGraph) với F07, F06, Plane READ, F03 và observability.

Xem runtime/wiring.py. Chỉ NỐI các hợp đồng đã có (agent.ports / agent.hitl ↔ validator / plane / f03 /
observability); không chứa nghiệp vụ mới. G07: không import executor/ — F08 (executor.agent_port.F08Executor) được
tiêm vào qua build_runtime(executor_factory=...) trong process F08 / test harness.
"""
from runtime.wiring import (
    ExecutorFactory,
    F07ApprovalRevalidator,
    F07ProposalValidator,
    FreshPlaneRead,
    ObservabilityTraceSink,
    PlaneReadSnapshotBridge,
    RecommenderFactory,
    RequesterTrackingReviewService,
    Runtime,
    SessionDirectory,
    StaticSessionDirectory,
    SystemClock,
    as_port_result,
    build_runtime,
)

__all__ = ['ExecutorFactory', 'F07ApprovalRevalidator', 'F07ProposalValidator', 'FreshPlaneRead',
           'ObservabilityTraceSink', 'PlaneReadSnapshotBridge', 'RecommenderFactory', 'RequesterTrackingReviewService',
           'Runtime',
           'SessionDirectory', 'StaticSessionDirectory', 'SystemClock', 'as_port_result', 'build_runtime']
