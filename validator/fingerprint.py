"""before_state_fingerprint của Work Item (D19) — CÙNG công thức với F08 (WI-14, executor_service_tham_khao.py).

Công thức: SHA-256(JCS(doc)), doc = WorkItemSummary.model_dump(mode='json') bỏ `provenance` (chỉ có ở
WorkItemDetail), assignee_ids và label_ids được sắp xếp (thứ tự trả về từ Plane không làm đổi fingerprint).
Gồm updated_at: mọi thay đổi trên Plane đều làm fingerprint đổi.

Bản sao, KHÔNG re-export từ executor: executor/service.py chưa có trong repo; bản tham khảo phụ thuộc
executor.store / executor.write_adapter (process F08, gần credential ghi) và validator/ không được import executor
(tests/test_validator_f07.py). tests/test_f07_fingerprint.py khóa golden vector và so với executor.service nếu có.

TODO: chuyển sang shared/hashing.py — cần Leader duyệt (một nơi tính hash duy nhất cho F07 và F08).
"""
from __future__ import annotations

from shared.hashing import canonical_json, sha256_hex
from shared.models import WorkItemSummary


def compute_work_item_fingerprint(item: WorkItemSummary) -> str:
    """SHA-256(JCS) trạng thái nghiệp vụ của work item (mọi trường DTO trừ provenance; id list đã sắp xếp)."""
    # D19 covers Plane business state only. Integration identity fields must
    # not silently change the F07/F08 fingerprint contract.
    doc = item.model_dump(mode='json', include={
        'work_item_id', 'project_id', 'title', 'description', 'assignee_ids',
        'state_id', 'cycle_id', 'label_ids', 'priority', 'due_date',
        'created_at', 'updated_at',
    })
    doc['assignee_ids'] = sorted(doc.get('assignee_ids') or [])
    doc['label_ids'] = sorted(doc.get('label_ids') or [])
    return sha256_hex(canonical_json(doc))


__all__ = ['compute_work_item_fingerprint']
