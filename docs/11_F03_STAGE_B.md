# F03 Stage B — vận hành Live RAG và hồ sơ kỹ năng

Stage B dùng Plane READ làm nguồn sự thật. SQLite FTS và Chroma chỉ là chỉ mục tăng tốc; mọi evidence lấy từ chỉ mục đều được đối chiếu lại theo project, assignee và `source_hash` của lần đọc Plane hiện tại.

## 1. Cấu hình Live UI

Các biến môi trường hỗ trợ:

```text
TASKMATE_F03=on
TASKMATE_F03_INDEX=on
TASKMATE_F03_SEMANTIC=on
TASKMATE_F03_INDEX_DIR=D:\du-lieu\taskmate\f03
TASKMATE_F03_SKILL_DB=D:\du-lieu\taskmate\f03\f03_index.sqlite3
```

- `TASKMATE_F03_INDEX_DIR` chứa `f03_index.sqlite3` và thư mục `chroma`.
- `TASKMATE_F03_SKILL_DB` (nếu đặt) là SQLite dùng chung cho hồ sơ; nếu bỏ, mặc định dùng `f03_index.sqlite3` trong `TASKMATE_F03_INDEX_DIR`.
- Đặt `TASKMATE_F03_SEMANTIC=off` nếu máy chưa có model embedding. F03 vẫn dùng FTS và lịch sử Work Item đọc trực tiếp từ Plane.
- Không dùng snapshot `seed_demo` trong Live Mode.
- Trang **Theo dõi → Nhân sự** (Agent mode) lưu hồ sơ vào cùng SQLite này. Vai trò và kỹ năng mặc định có thể dùng
  chung trong workspace; Owner có thể ghi đè hoặc ẩn kỹ năng tại một project. Workspace được phân vùng theo
  `PLANE_WORKSPACE_SLUG`. Bằng chứng Work Item luôn gắn với project và không được dùng trong hồ sơ chung; F03 chỉ
  nhận bằng chứng project tương ứng. Vai trò chuyên môn chỉ là ngữ cảnh, không phải bằng chứng năng lực độc lập.

Model embedding không được tải trên luồng request UI. Lần đồng bộ trong request có ngân sách giới hạn; phần Chroma còn lại được chuyển sang một worker nền duy nhất của `LiveIndex`.

## 2. Lấy UUID thật từ Plane

Lấy `project_id` từ URL/API Plane hoặc danh sách project đã cấu hình cho TaskMate. Sau đó liệt kê UUID thành viên:

```powershell
.\.venv\Scripts\python.exe -m f03.skill_import --list-members --project-id <PROJECT_UUID>
```

Lệnh chỉ thực hiện Plane READ. Danh sách thành viên phải được đọc đầy đủ trước khi dùng để kiểm tra hồ sơ.

## 3. Chuẩn bị và kiểm tra JSON

Sao chép [f03_skill_profiles.template.json](templates/f03_skill_profiles.template.json), rồi thay các placeholder bằng UUID thật. Không dùng `seed_demo`; `provenance` của kỹ năng chỉ nhận `self_reported` hoặc `verified`.

Evidence kiểu `PLANE_WORK_ITEM` phải là Work Item thật trong cùng project và đang/đã được giao cho chính member đó. Evidence kiểu `OTHER` hoặc `SKILL_PROFILE` cần mô tả và provenance rõ ràng.

Kiểm tra mà không ghi:

```powershell
.\.venv\Scripts\python.exe -m f03.skill_import --json .\skill_profiles.json --dry-run --db D:\du-lieu\taskmate\f03\f03_index.sqlite3
```

Import thật:

```powershell
.\.venv\Scripts\python.exe -m f03.skill_import --json .\skill_profiles.json --db D:\du-lieu\taskmate\f03\f03_index.sqlite3
```

Import lại cùng dữ liệu là idempotent theo `skill_id`. Để thay toàn bộ hồ sơ của một project, phải xác nhận đúng UUID; thao tác xóa và ghi chạy trong một transaction:

```powershell
.\.venv\Scripts\python.exe -m f03.skill_import --json .\skill_profiles.json --db D:\du-lieu\taskmate\f03\f03_index.sqlite3 --replace-project --confirm-project <PROJECT_UUID>
```

## 4. Đồng bộ và kiểm tra chỉ mục

Đồng bộ thủ công từ Plane READ:

```powershell
.\.venv\Scripts\python.exe -m f03.index_sync --project-id <PROJECT_UUID> --index-dir D:\du-lieu\taskmate\f03
```

Xem trạng thái mà không đồng bộ:

```powershell
.\.venv\Scripts\python.exe -m f03.index_sync --project-id <PROJECT_UUID> --index-dir D:\du-lieu\taskmate\f03 --status
```

Kết quả `COMPLETE` chỉ có nghĩa các pha được bật đã xử lý hết snapshot Plane đầy đủ. `PARTIAL`, `DEFERRED`, `SKIPPED_BUSY` hoặc limitation trong Recommendation phải được giữ nguyên, không được diễn giải thành đồng bộ hoàn chỉnh.

Để xác nhận Live UI đang dùng đúng kho dữ liệu:

1. Kiểm tra `TASKMATE_F03_INDEX_DIR` và `TASKMATE_F03_SKILL_DB` trỏ tới đường dẫn dự kiến.
2. Chạy `f03.index_sync --status` cho đúng project.
3. Gửi một yêu cầu F03 trong UI và kiểm tra trace diagnostic: `plane_read.source` là `fresh`/`cache`, cùng trạng thái `index.fts` và `index.chroma`.
4. Xác nhận Recommendation chỉ dẫn Work Item và member hiện vẫn tồn tại trong lần Plane READ hiện tại.

## 5. Giới hạn xác nhận

Test offline dùng Plane mock, SQLite thật và fake embedder. Semantic Việt–Anh với `multilingual-e5-small` chỉ được xác nhận khi model đã có sẵn cục bộ và chạy test với `TASKMATE_TEST_E5=1`; quy trình không tự tải model. Anthropic Live và Plane Live không được gọi trong đợt kiểm thử offline Stage B.
