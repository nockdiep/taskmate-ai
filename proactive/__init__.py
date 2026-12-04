"""V3.2 §3, §7, §8 — Proactive: detector thuần Python → alert/job → Agent nền READ-only (cùng lõi LangGraph) → UI.

Bật bằng TASKMATE_PROACTIVE_ENABLED (mặc định tắt; cần TASKMATE_SYNC_ENABLED vì detector chạy trên snapshot đã
publish). Detector chỉ KÍCH HOẠT, không chọn giải pháp, không tạo proposal; Agent nền tự chọn công cụ."""
