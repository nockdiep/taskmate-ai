# TaskMate AI | Leader D0/D2 handoff pack
**Mục đích:** nền tảng để 5 người bắt đầu code song song; KHÔNG phải ứng dụng TaskMate AI hoàn chỉnh.

## Cài đặt
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
pytest            # 48 test; pyproject.toml đã cấu hình pythonpath
```

Để kết nối Plane MCP qua stdio, cài thêm SDK bằng `pip install -r plane/requirements-live.txt` và chuẩn bị Node.js cùng npx.

## Bản hợp nhất thử nghiệm (`dev/taskmate-local-run`)

Nhánh này hợp `feature/ui`, `feature/validator-evals`, `feature/plane` và `feature/f03-rag`.
Chạy giao diện bằng `streamlit run ui/app.py --browser.gatherUsageStats false` sau khi cài dependencies.
UI vẫn dùng backend mock như mô tả trong `ui/README.md`; hợp mã chưa thay các service mock bằng module thật.
Chạy kiểm thử kèm dữ liệu MiniShop:

```bash
WI08_EXCEL='evals/sources/Dữ liệu giả lập.xlsx' python -m pytest
```

Các kiểm thử Chroma cần `chromadb`, `sentence-transformers` và model embedding; nếu thiếu thì được đánh dấu skip.

## Các module nền tảng
- `shared/models.py`: Pydantic models nền từ bộ v1.4 trước đó.
- `shared/contracts.py`: bổ sung tối thiểu `WorkCandidate`, `ToolResult[T]` để bàn giao D0 (đề xuất cần review).
- `shared/hashing.py`: canonical JSON (JCS) + SHA-256 cho `payload_hash` và `source_hash`. **Mọi nhánh gọi hàm ở đây, không tự viết.**
- `shared/errors.py`: mã lỗi, mã rule F07 (`F07-*`), retryable mặc định.
- `shared/config.py`, `.env.example`: `load_settings()` / `load_dotenv()`; không chứa token ghi Plane.
- `executor/credentials.py`: nơi duy nhất đọc `PLANE_WRITE_TOKEN`, chỉ chạy được trong process F08.
- `docs/01`–`07`: phạm vi, kiến trúc, rủi ro, nghiệm thu, GitHub, quyết định, tin nhắn nhóm.
- `tests/`: unit + contract tests cho shared (gồm test vector hash); chưa thay thế integration tests của các nhánh.
- `docs/09_REVIEW_FIXES.md`: các lỗi đã vá sau review và thay đổi các nhánh cần biết.
- `docs/10_PLANE_SETUP.md`: **WI-26** — Cấu hình Plane Cloud, biến môi trường (`USE_MOCK_PLANE`, `PLANE_API_TOKEN`, `PLANE_MCP_SERVER_VERSION=0.1.5`, `PLANE_WRITE_TOKEN` cho F08) và bảng xử lý lỗi thường gặp.

**Trạng thái:** D02 chưa khóa; Plane Gate chưa chạy; không có live Plane credentials; LLM ID chưa được gọi thử. Không commit `.env`. Mọi Plane WRITE phải qua F08 riêng biệt.
