"""Canonical JSON + SHA-256 dùng chung cho payload_hash và source_hash (D03, D11).

MỌI nhánh (F06, F07, F08, UI) phải gọi hàm ở đây, không tự viết lại.
Test vector cố định nằm ở tests/test_hashing.py; đổi kết quả = đổi hợp đồng = tăng SCHEMA_VERSION.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any


class CanonicalJSONError(ValueError):
    pass


def _check(obj: Any, path: str = "$") -> None:
    if obj is None or isinstance(obj, (bool, int, str)):
        return
    if isinstance(obj, float):
        raise CanonicalJSONError(f"{path}: không dùng số thực trong dữ liệu được hash")
    if isinstance(obj, list):
        for i, x in enumerate(obj):
            _check(x, f"{path}[{i}]")
        return
    if isinstance(obj, dict):
        for k, x in obj.items():
            if not isinstance(k, str) or not k.isascii():
                raise CanonicalJSONError(f"{path}: key phải là chuỗi ASCII")
            _check(x, f"{path}.{k}")
        return
    raise CanonicalJSONError(f"{path}: kiểu {type(obj).__name__} không hỗ trợ — dump mode='json' trước")


def canonical_json(obj: Any) -> bytes:
    """JCS (RFC 8785) cho tập dữ liệu của TaskMate.

    Với key ASCII và không có số thực, json.dumps(sort_keys, separators gọn, ensure_ascii=False)
    cho đúng byte như JCS (cùng thứ tự key, cùng quy tắc escape, UTF-8). Hai điều kiện đó được
    kiểm tra; vi phạm thì báo lỗi thay vì hash sai.
    """
    _check(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_source_text(text: str) -> str:
    """D11: NFC + CRLF/CR → LF. Span [start, end) tính theo code point trên chuỗi này."""
    text = unicodedata.normalize("NFC", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compute_source_hash(text: str) -> str:
    return sha256_hex(normalize_source_text(text).encode("utf-8"))


def compute_payload_hash(*, action_id: str, project_id: str, operation: str, revision: int, payload: Any) -> str:
    """D03: SHA-256(JCS({action_id, project_id, operation, revision, payload})).

    `payload` là model OperationPayload; dạng đưa vào hash lấy từ payload_for_hash().
    """
    from shared.models import Operation, payload_for_hash  # tránh import vòng

    doc = {
        "action_id": action_id,
        "operation": Operation(operation).value,
        "payload": payload_for_hash(payload),
        "project_id": project_id,
        "revision": revision,
    }
    return sha256_hex(canonical_json(doc))
