# D0 test result (sau bản vá review)
Command: `pytest` (pyproject.toml cấu hình `pythonpath = ["."]`, không cần `python -m`)

```
................................................                         [100%]
48 passed
```

Gồm: 15 test gốc trong `test_models.py` + `test_contracts.py` (3 test sửa để dùng hash thật thay `'abc'`/`'h'`); 6 test hash + test vector (`test_hashing.py`); 20 test hồi quy cho lỗi tìm thấy khi review (`test_review_fixes.py`); 7 test cấu hình/credential (`test_config.py`).
Đây vẫn chỉ là test shared models, chưa phải Plane Gate hay end-to-end.
