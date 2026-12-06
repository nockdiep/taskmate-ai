"""WI-03.2 Adaptive P06 — dependency của một kết quả phân tích nền đã xác minh.

Khóa dependency suy ra từ claim ĐÃ xác minh (proactive/grounding.py) — chỉ những gì kết luận thực sự dựa vào:
- WI:<id>        Work Item đích / Work Item trùng / Work Item được dẫn trong ACTION_PLAN (title, state_group, assignees,
                 priority, due_date, cycle).
- EVIDENCE:<id>  Work Item là evidence F03 lồng của candidate đã dùng (title, state_group, assignees).
- MEMBER:<id>    eligibility của candidate (status, eligible).
- WORKLOAD:<id>  số việc đang mở của candidate trong snapshot.
- ROSTER         tập thành viên đủ điều kiện của project (đề xuất nhân sự phụ thuộc vào ai có thể được chọn).
ACTION_PLAN: WI của work_item_refs + đích proposal; MEMBER/WORKLOAD/EVIDENCE/ROSTER cho người được nêu hoặc đề xuất giao.

Digest tính từ snapshot ĐÃ publish (cùng nguồn với detector) và CHỈ gồm trường nghiệp vụ: không generation_id,
fetched_at, updated_at, description → đổi dữ liệu không liên quan không làm phân tích lại.
UNKNOWN = dữ liệu thiếu (state_group/assignees chưa xác minh) → không kết luận được; MISSING = đối tượng không còn.
skill_evidence_refs (kho kỹ năng F03) không có trong snapshot → chưa theo dõi được (giới hạn đã nêu).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

UNKNOWN = 'UNKNOWN'
MISSING = 'MISSING'
_OPEN = frozenset({'backlog', 'unstarted', 'started'})
_CLOSED = frozenset({'completed', 'cancelled'})


def dependency_keys(claim: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    if claim.get('work_item_id'):
        keys.append(f"WI:{claim['work_item_id']}")
    if claim.get('duplicate_of'):
        keys.append(f"WI:{claim['duplicate_of']}")
    if claim.get('conclusion') == 'ACTION_PLAN':
        # B3: phương án dựa vào các Work Item được dẫn (phương án, đích đề xuất) và — nếu nêu/đề xuất giao người —
        # tư cách thành viên, khối lượng việc, evidence F03 của từng người và roster đủ điều kiện.
        keys += [f'WI:{w}' for w in claim.get('work_item_refs') or []]
        for o in claim.get('options') or []:
            target = (o.get('proposal') or {}).get('work_item_id')
            if target:
                keys.append(f'WI:{target}')
        wi = {k[3:] for k in keys if k.startswith('WI:')}
        people = claim.get('member_evidence') or {}
        for mid, evidence in people.items():
            keys += [f'MEMBER:{mid}', f'WORKLOAD:{mid}']
            keys += [f'EVIDENCE:{e}' for e in evidence or [] if e not in wi]
        if people:
            keys.append('ROSTER')
    if claim.get('conclusion') == 'STAFFING_RECOMMENDATION':
        keys.append('ROSTER')
        for cand in claim.get('candidates') or []:
            mid = cand['member_id']
            keys += [f'MEMBER:{mid}', f'WORKLOAD:{mid}']
            keys += [f'EVIDENCE:{e}' for e in cand.get('evidence') or [] if e != claim.get('work_item_id')]
    return sorted(set(keys))


def _h(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:24]


def _known_assignees(w: dict[str, Any]) -> bool:
    return w.get('assignees_known') is not False and isinstance(w.get('assignee_ids'), list)


def compute(keys: Iterable[str], items: list[dict[str, Any]], members: list[dict[str, Any]]) -> dict[str, str]:
    by_wi = {w['work_item_id']: w for w in items}
    by_mem = {m['member_id']: m for m in members}
    out: dict[str, str] = {}
    for key in keys:
        kind, _, ref = key.partition(':')
        if kind in ('WI', 'EVIDENCE'):
            w = by_wi.get(ref)
            if w is None:
                out[key] = MISSING
            elif not w.get('state_group') or not _known_assignees(w):
                out[key] = UNKNOWN
            else:
                fields = ['title', 'state_group', 'priority', 'due_date', 'cycle_id'] if kind == 'WI' else \
                    ['title', 'state_group']
                out[key] = _h({**{f: w.get(f) for f in fields}, 'assignee_ids': sorted(w['assignee_ids'])})
        elif kind == 'MEMBER':
            m = by_mem.get(ref)
            out[key] = MISSING if m is None else _h({'status': m.get('status'), 'eligible': m.get('eligible')})
        elif kind == 'ROSTER':
            out[key] = _h(sorted(m['member_id'] for m in members
                                 if m.get('eligible') and m.get('status') == 'active'))
        elif kind == 'WORKLOAD':
            out[key] = _workload(ref, items)
        else:
            out[key] = UNKNOWN
    return out


def _workload(member_id: str, items: list[dict[str, Any]]) -> str:
    count = 0
    for w in items:
        group = (w.get('state_group') or '').lower()
        if group in _CLOSED:
            continue
        known = _known_assignees(w)
        if group not in _OPEN:                 # không rõ mở/đóng: chỉ ảnh hưởng nếu có thể là việc của member
            if not known or member_id in w['assignee_ids']:
                return UNKNOWN
            continue
        if not known:
            return UNKNOWN                     # việc đang mở chưa rõ người phụ trách → workload không xác định
        count += member_id in w['assignee_ids']
    return _h({'open': count})


def compare(old: dict[str, str], new: dict[str, str]) -> str:
    """SAME | CHANGED | UNKNOWN. Dữ liệu mới thiếu (UNKNOWN ở chỗ trước đó đã biết) → UNKNOWN (không kết luận)."""
    if any(new.get(k) == UNKNOWN and v != UNKNOWN for k, v in old.items()):
        return 'UNKNOWN'
    return 'SAME' if all(new.get(k) == v for k, v in old.items()) else 'CHANGED'


__all__ = ['dependency_keys', 'compute', 'compare', 'UNKNOWN', 'MISSING']
