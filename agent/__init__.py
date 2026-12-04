"""WI-09 — LangGraph Agent skeleton, F05 Chat-to-Work extraction và dynamic read-tool loop.

Ranh giới (SPEC v7.2 §0, §3, §9):
- Agent chỉ có READ tool registry (8 contract §9.1); không có đường gọi WRITE/F08.
- LLM quyết định bước tiếp theo; backend chỉ phủ quyết bằng guard, không hardcode pipeline.
- Proposal tạo ra luôn ở DRAFT; khi F07/F06 chưa nối, Agent fail closed (BLOCKED).

Dùng shared schema của WI-06 (shared.models, shared.contracts); không định nghĩa lại DTO dùng chung.
"""
