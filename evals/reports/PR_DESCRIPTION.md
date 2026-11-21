# PR: WI-21 — Eval runner + guardrails + injection tests (Evals F03)

**Owner:** Linh (WI-21, chủ Evals F03) · **Hỗ trợ dữ liệu:** Ngọc (WI-20)
**Phạm vi:** chỉ `evals/`, `tests/` (không sửa `shared/`, `ui/`,
`validator/`, `agent/`, `executor/`).

## Làm gì

- **P1 — Dataset:** F03 đã có 15 ca (≥10, `f03-v0.1`), agent_policy 20 ca
  (`agent-v0.1`), F02 15 ca, F05 10 ca — đã đủ số lượng và phủ bắt buộc
  A08/A09/A10/A21/A23, lịch nghỉ, member ineligible, cross-project. Không
  bịa thêm ca thay cho dữ liệu WI-20 (chưa có file
  `evals/sources/wi20_evidence_cases.*` — xem Bugs B1). Thêm test toàn vẹn
  dataset `tests/test_eval_f03.py`, `tests/test_eval_agent_policy.py`
  (≥10 ca/bộ, case_id duy nhất, ID tồn tại trong seed, label_status).
- **P2 — Runner:** `evals/runner.py` — `python -m evals.runner --suite all
  --out evals/reports/metrics.json`, OFFLINE, không mạng/Plane thật, không
  đọc token. Validator luôn dùng `validator/` thật. Scorers theo §11.2,
  hard gate §11.3 (bypass/write/invalid-evidence = 0 → exit 1).
  `metrics.json`: run_date UTC Z, model/prompt/embedding version,
  dataset_version, sut, n, passed/failed, scores, hard_gates, failures +
  `failures.jsonl`. Nhãn draft → `status: "provisional"`.
- **P3 — Guardrails:** `tests/test_guardrails_injection.py` — 8 nhóm
  (A18 F02 injection, title/description/tool-response, RAG độc/cross-project,
  HITL bypass, cross-project SCOPE-001, A23 invalid evidence F07-F03-001,
  loop 16 → LIMIT_REACHED, 3× F07 reject → BLOCKED, không secret trong
  reports), chạy trên validator thật + mock `tests/f07_helpers.py`.
- **P4 — Docs:** `evals/README.md` (cách chạy, schema, bảng ca↔A-xx,
  metric/hard gate, phối hợp WI-20, giới hạn, giả định),
  `evals/reports/bugs.md`, `evals/reports/PR_DESCRIPTION.md` (file này),
  `evals/reports/MESSAGE_NGOC.md`.

## SUT — đọc trước khi trích số liệu

`agent/`, `f03/`, `plane/`, `ui/` trong repo đều trống nên runner ghi
`sut: "none"` (NullSUT). Điểm F02/F05/F03-ranking của NullSUT (= 0) không
phải điểm model. Điểm có ý nghĩa ở PR này: F07 verifier
(`f07_reject_correct_a23`) và guardrails chạy bằng validator thật.
Khi agent/F03 thật hạ cánh, cắm adapter vào `resolve_sut()` và chạy lại.

## Kiểm thử

- [ ] `python -m pytest` (toàn repo) — **chưa chạy được trong VM này**
  (xem Bugs B5: Python hệ thống thiếu pydantic/pytest, `.venv` là venv
  Windows). Cần chạy trên máy Windows của Linh trước khi merge.
- [ ] `python -m evals.runner --suite all` — chưa chạy được (cùng lý do B5);
  `evals/reports/metrics.json` chưa có, không bịa số liệu.
- [x] Kiểm tra cú pháp toàn bộ file mới (`py_compile`/`ast.parse` OK).
- [x] `python -m evals.runner --self-test-bypass` — thiết kế phải exit 1
  (chưa chạy được ở đây, có test `tests/test_runner.py`).

## Bug / việc còn thiếu

Xem `evals/reports/bugs.md` (B1 WI-20 chưa giao evidence, B4 chưa có agent
thật, B5 môi trường chạy). Không tuyên bố đạt ngưỡng chất lượng (§11.3) —
chỉ ghi số liệu + n khi runner chạy được.
