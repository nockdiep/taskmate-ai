"""Payload chuẩn của sự kiện `f03.recommendation` (§10.2) dựng từ một `Recommendation` — dùng CHUNG cho Agent
LangGraph (live) và Agent mock của UI, để Trace Viewer chỉ phải đọc một dạng payload.

- Chỉ dùng đúng các trường của observability.schema.EVENT_FIELDS[F03_RECOMMENDATION]; kết quả đã qua
  validate_payload (trường lạ / sai kiểu → TraceSchemaError, không ghi trace sai schema).
- Không ghi rationale/related_experience (văn bản LLM tự do). `gaps` và `limitations` là văn bản ngắn: che tên
  hiển thị của ứng viên ([PERSON]), xóa secret, cắt độ dài; người gọi có thể truyền thêm `redact` (vd. Agent che
  tên thành viên/từ có thể là tên riêng đã biết trong phiên).
- Thứ tự `candidate_ids` = thứ hạng (rank 1 trước). `evidence_ids`/`skill_refs`/`gaps` là hợp (không trùng, giữ
  thứ tự) trên mọi ứng viên — schema không có cấu trúc theo từng ứng viên.
"""
from __future__ import annotations

import re
from typing import Callable, Iterable

from shared.models import EventType, Recommendation

from observability.privacy import redact_text, truncate_text
from observability.schema import validate_payload

MAX_LIST_ITEMS = 50
MAX_ITEM_CHARS = 200


def _dedup(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))[:MAX_LIST_ITEMS]


def _mask_names(text: str, names: list[str]) -> str:
    for name in sorted(set(names), key=len, reverse=True):
        text = re.sub(r'(?<!\w)' + re.escape(name) + r'(?!\w)', '[PERSON]', text, flags=re.IGNORECASE)
    return text


def f03_recommendation_payload(rec: Recommendation, *,
                               redact: Callable[[str], str] | None = None) -> dict:
    cands = sorted(rec.candidates, key=lambda c: c.rank)
    names = [c.display_name.strip() for c in cands if c.display_name and len(c.display_name.strip()) >= 2]

    def clean(text: str) -> str:
        out = redact_text(_mask_names(text, names))
        if redact is not None:
            out = redact(out) or ''
        return truncate_text(out, MAX_ITEM_CHARS)

    payload = {
        'eligible_count': len(rec.eligible_member_ids),
        'evaluated_count': len(rec.evaluated_member_ids),
        'candidate_ids': [c.member_id for c in cands],
        'evidence_ids': _dedup(wid for c in cands for wid in c.evidence_work_item_ids),
        'skill_refs': _dedup(ref for c in cands for ref in c.skill_evidence_refs),
        'gaps': _dedup(clean(g) for c in cands for g in c.gaps),
        'data_complete': rec.data_complete,
        'limitations': _dedup(clean(x) for x in rec.limitations),
        'model_version': rec.model_version,
    }
    return validate_payload(EventType.F03_RECOMMENDATION, payload)


__all__ = ['f03_recommendation_payload', 'MAX_LIST_ITEMS', 'MAX_ITEM_CHARS']
