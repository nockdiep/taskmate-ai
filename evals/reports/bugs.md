# Bugs / vấn đề phát hiện — WI-21 (Evals F03)

Ghi lỗi THẬT tìm thấy khi chạy eval/guardrails. Không tự sửa module của
nhánh khác — gửi kèm cách tái hiện cho chủ module. Trạng thái: OPEN trừ khi
ghi khác.

## B1 — WI-20 chưa giao evidence cases (thiếu dữ liệu, không phải bug code)

- **Vấn đề:** Không có file `evals/sources/wi20_evidence_cases.*` trong repo.
  Mọi ca F03 hiện có source `WI-21` (10 ca) hoặc `pre-v0.1-draft` (5 ca),
  không ca nào source `WI-20`.
- **Ảnh hưởng:** Các ca A08/A09/A10/A21/A23 của WI-21 hiện chỉ dùng dữ liệu
  seed WI-03 + dữ liệu tổng hợp của Linh; chưa đối chiếu được với evidence
  thật từ tích hợp F03/RAG của Ngọc (retrieval Chroma, project/member
  filters, `data_complete`, fallback).
- **Cần Ngọc bổ sung:** xem `evals/reports/MESSAGE_NGOC.md`.
- **Tái hiện:** `ls evals/sources/` — chỉ có file WI-06 (.xlsx/.docx) và
  `f03_assignee.pre_v0.1_draft.jsonl`; `grep -c '"source": "WI-20"' evals/f03_assignee.jsonl` → 0.
- **Owner:** Ngọc (WI-20). **Trạng thái:** OPEN.

## B2 — (Đã kiểm, không phải bug) F03-006: A08 nhưng expected_data_complete=true

- **Kết luận:** Không phải bug. A08 ở đây là mức ứng viên: MEM-07 không có
  lịch sử Work Item, skill BigQuery tự khai từ 02/2025 → fit
  `INSUFFICIENT_DATA` kèm limitation, evidence rỗng. Dữ liệu cấp ca vẫn đủ
  để đánh giá các ứng viên còn lại nên `expected_data_complete=true`.
- Ghi lại để tránh người khác "sửa" nhầm thành `false`.

## B3 — (Đã kiểm, không phải bug) F03-002 / F03-007: acceptable_top3 có 4 người

- **Kết luận:** Không phải bug theo schema hiện tại (`acceptable_top3` là
  tập ứng viên chấp nhận được, không giới hạn đúng 3). Ghi vào
  `evals/README.md` mục Giả định để nhóm thống nhất khi review.

## B4 — Repo chưa có agent thật / mock ui/services (giới hạn, không phải bug)

- **Vấn đề:** `agent/`, `f03/`, `plane/`, `ui/` đều trống; không có
  `ui/services` (MockF05Agent, MockRecommender, MockValidator, MockExecutor,
  MockPlaneStore). Runner ghi `sut: "none"` và dùng NullSUT.
- **Ảnh hưởng:** F02 P/R/F1, F05 accuracy và F03 top1/top3 đo được ở WI-21
  là điểm của NullSUT (= 0), không phải điểm model. Điểm có ý nghĩa là nhóm
  F07 verifier + guardrails (validator thật).
- **Owner:** Nhánh 1 (Agent) + Nhánh 3 (F03). **Trạng thái:** OPEN —
  khi agent/F03 thật hạ cánh, cắm adapter vào `evals/runner.py::resolve_sut()`
  và chạy lại toàn bộ eval.

## B5 — Runner chưa chạy được trong VM này (môi trường, không phải bug code)

- **Vấn đề:** Python hệ thống (3.12) không có `pydantic`/`pytest`
  (requirements: `pydantic>=2.8,<3`, `pytest>=8,<10`); `.venv` trong repo
  là venv Windows (Python 3.13, `C:\Users\Admin\...`), không dùng được
  trên Linux. Theo chỉ đạo: không pip install lung tung vào repo, không dùng
  `.venv` trong zip.
- **Ảnh hưởng:** `pytest` và `python -m evals.runner` chưa chạy được ở đây
  để lấy số liệu thật; `evals/reports/metrics.json` chưa được tạo (không bịa).
  Toàn bộ code mới đã được kiểm tra cú pháp (`py_compile`/`ast.parse` OK),
  nhưng chưa có kết quả pass/fail thật.
- **Cách chạy thật:** trên máy Windows của Linh (VS Code, venv Python 3.13
  của repo): `python -m pytest` rồi `python -m evals.runner --suite all`.
  Xem `evals/reports/metrics.NOT_RUN.md`.
- **Trạng thái:** OPEN (chặn việc xác nhận số liệu).
