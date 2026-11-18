# D0 | Kiến trúc, ranh giới và interface
**Luồng chuẩn:** User/Streamlit → LangGraph Agent (F01/F02/F05; tool READ + F03) → ProposedAction → F07 deterministic → F06 review/interrupt → F07 revalidate → F08 isolated executor → Plane read-back → audit/trace.

- Plane = source of truth cho Work Item; SQLite = state/approval/audit/profile/trace; Chroma = retrieval evidence, không phải nguồn quyền.
- Agent không nhận Plane WRITE credential; chỉ F08 nhận credential ghi. Plane MCP chính thức là ưu tiên; adapter FastMCP/REST là fallback sau API Gate, không tự giả định MCP hỗ trợ.
- READ tool registry: list_projects, list_members, search_work_items, get_work_item, list_cycles, list_labels, list_states, recommend_assignees. F03 tự quản lý tool nội bộ. Tool READ phải trả completeness/provenance và lỗi có mã.
- RBAC = TaskMate policy ∩ quyền Plane thực tế; actor lấy từ server session. Member chỉ tự duyệt hành động tự giao/không giao, priority none/low/medium, không Cycle và không deadline quá khứ nếu có quyền Plane; hành động khác yêu cầu Owner/role có thẩm quyền; không có quyền thì escalate.
- Batch để hiển thị; hash, approval và execution theo action. CREATE + Cycle = 1 action, 2 execution steps; lỗi bước 2 → PARTIAL_SUCCESS, không tạo lại task.
- Operation enum **wire values**: CREATE_WORK_ITEM, UPDATE_WORK_ITEM, ASSIGN, ATTACH_CYCLE. Từ CREATE/UPDATE trong tài liệu chỉ là cách gọi ngắn.

## Shared DTOs tối thiểu
- `WorkCandidate` (đề xuất interface D0 bổ sung): candidate_id, project_id, draft, evidence_refs, existing_work_item_id, needs_clarification. Chưa có quyền WRITE.
- `ProposedAction` (File 01): action_id, project_id, source_feature, operation, payload, revision, payload_hash, read_complete, evidence_refs, status, created_at; `operation == payload.operation`.
- `ToolResult[T]` (đề xuất interface D0 bổ sung): tool_name, call_id, status, data, read_complete, error_code, provenance, observed_at. ERROR/INCOMPLETE không được coi là kết quả đọc đầy đủ. Khi `data` là `PaginatedResult` thì `read_complete` phải bằng `data.complete`.
- `payload_hash` / `source_hash`: chỉ tính bằng `shared/hashing.py` (JCS + SHA-256, test vector ở `tests/test_hashing.py`). `ProposedAction.hash_is_valid()` để F07/F08 kiểm tra.
- F06: trường hash trong quyết định là `reviewed_payload_hash` (trùng tên với `Approval`, theo D25).
- Các model dùng chung khác trong `shared/models.py`: ProposalBatch, Approval, Execution, Recommendation, AgentState, ContractError, PermissionSnapshot.

**Lưu ý về freeze:** `WorkCandidate`/`ToolResult` là interface bổ sung phục vụ phân công, cần nhóm rà cùng File 01/02 trước khi D02 chính thức CHỐT. Không tự coi là schema đã hợp nhất.
