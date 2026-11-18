# D0 | Bảng rà đầu ra API / fixture / eval
| Nhánh | Đầu ra cần nộp | Kiểm tra tối thiểu |
|---|---|---|
| Agent | Agent graph + tool registry READ + state/checkpointer | Không gọi WRITE; 15 calls/60s; interrupt/resume |
| Plane | API Gate evidence, READ DTO mapper, mock/live adapters, F08 | G01–G10 có log; create timeout reconcile |
| F03/RAG | seed skill/history/workload, Recommendation, retrieval | top 3, evidence IDs, all eligible/limitations |
| UI/HITL | Streamlit proposal/review/trace, F06 GET/POST | action-level approval, edit invalidation, submission_id idempotency |
| Validator/Evals | F07 policy rules, negative tests, eval report | 0 bypass, 0 unauthorized write, 0 invalid evidence ID after F07 |
| Leader | shared package, schema/contract baseline, .env.example, PR rules | import tests pass; no secrets; decisions communicated |

**Bộ eval tối thiểu:** 10 ca/bộ theo v7.2; bắt buộc ca thành công, thiếu dữ liệu, trùng, ambiguous assignee, cross-project, injection, stale hash, expired approval, retry CREATE timeout, insufficient F03 evidence. Dữ liệu thật và dữ liệu seed phải được phân biệt.

**Chưa làm ở gói D0:** triển khai API Plane, LangGraph graph, RAG inference, F07 policy engine, F08 live writes, giao diện hoàn chỉnh. Đây là đầu ra của từng nhánh, không phải phần leader phải viết trước 12h.
