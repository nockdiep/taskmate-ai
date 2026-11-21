# metrics.json chưa được tạo — runner chưa chạy được ở đây

**Lý do (Bugs B5):** Python hệ thống trong VM này (3.12) không có
`pydantic`/`pytest` (requirements: `pydantic>=2.8,<3`, `pytest>=8,<10`);
`.venv` trong repo là venv Windows (Python 3.13, đường dẫn
`C:\Users\Admin\...`), không dùng được trên Linux. Theo chỉ đạo, không
pip install lung tung vào repo và không dùng `.venv` trong zip, nên
`pytest` và `python -m evals.runner` chưa chạy được ở đây.

**Không bịa số liệu:** file `evals/reports/metrics.json` (và `failures.jsonl`)
cố tình chưa được tạo. Mọi con số pass/fail phải lấy từ lần chạy thật dưới đây.

## Cách chạy thật (máy Windows của Linh, VS Code, venv Python 3.13 của repo)

```bash
python -m pytest
python -m evals.runner --suite all --out evals/reports/metrics.json
python -m evals.runner --self-test-bypass   # phải exit 1, không ghi metrics
```

Sau đó kiểm tra `evals/reports/metrics.json` có đủ: `run_date` (UTC, hậu tố
Z), `model_version` = `claude-sonnet-5-5`, `prompt_version`, `embedding_model`
= `intfloat/multilingual-e5-small`, `dataset_version` từng suite, `sut`,
`n` = {f02: 15, f03: 15, f05: 10, agent_policy: 20}, `passed`/`failed`,
`scores`, `hard_gates` (bypass/write/invalid-evidence đều 0), `failures`,
và `status` = `provisional` (nhãn draft).

## Đã kiểm tra được ở đây (không cần pydantic/pytest)

- Cú pháp toàn bộ file mới: `py_compile` / `ast.parse` OK
  (`evals/runner.py`, `tests/test_eval_f03.py`,
  `tests/test_eval_agent_policy.py`, `tests/test_guardrails_injection.py`,
  `tests/test_runner.py`).
- Đếm ca bằng JSON chuẩn: f03 15, agent_policy 20, f02 15, f05 10;
  phủ A08/A09/A10/A21/A23, cross-project, lịch nghỉ, ineligible.
