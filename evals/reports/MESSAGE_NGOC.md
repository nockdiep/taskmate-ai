# Tin nhắn gửi Ngọc (WI-20)

Chào Ngọc, mình là Linh (WI-21, Evals F03). Mình vừa xong runner + guardrails
cho WI-21, cần Ngọc hỗ trợ mấy mục dưới đây để hoàn thiện ca A08/A09/A10/A21/A23:

**1. Bug / thiếu dữ liệu (chi tiết ở `evals/reports/bugs.md`):**
- B1: Chưa có file `evals/sources/wi20_evidence_cases.*` trong repo nên các
  ca F03 hiện tại chưa có ca nào source `WI-20` — mình không bịa thay.
- B4: Repo chưa có agent thật / mock `ui/services` nên runner đang ghi
  `sut: "none"`; điểm ranking đo được hiện là của NullSUT, chưa phải điểm model.
- B5: Runner + pytest chưa chạy được trong VM này (thiếu pydantic/pytest,
  `.venv` là venv Windows) — mình sẽ chạy thật trên máy mình rồi cập nhật
  `metrics.json` sau.

**2. Ca cần Ngọc bổ sung dữ liệu:**
- Evidence cases WI-20 cho A08 (thiếu lịch sử → INSUFFICIENT_DATA),
  A09 (lịch sử tương tự → ID hợp lệ), A10 (RAG thiếu ứng viên → vẫn
  evaluated = eligible), A21 (project ≥ 8 member), A23 (evidence ID bịa /
  của người khác → F07 reject) — ưu tiên A08 và A10 vì hiện mỗi loại mới
  có 1 ca.
- Kết quả kiểm tra retrieval Chroma thực tế (project/member filters,
  `data_complete`, fallback khi RAG thiếu) để mình đối chiếu với
  `retrieval_mock` trong các ca F03.
- Nếu có ca nào trong các ca trên mà dữ liệu thật khác với seed WI-03 thì
  báo mình để cập nhật nhãn, đừng để lệch seed.

Cảm ơn Ngọc nhiều nhé!
— Linh
