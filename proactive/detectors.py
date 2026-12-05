"""Detector thuần Python (V3.2 §3) trên snapshot ĐẦY ĐỦ đã publish. Không gọi LLM, không gọi Plane.

Điều kiện chung: bỏ qua việc completed/cancelled; thiếu state_group → abstain (không phát cảnh báo); snapshot không
đầy đủ thì không gọi detector (service chỉ gọi sau khi publish). Fingerprint = hash canonical của rule + subject +
trường nghiệp vụ liên quan — KHÔNG gồm fetched_at/generation (tránh cảnh báo giả mỗi lần sync).
"""
from __future__ import annotations

import hashlib
import json
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from shared.models import BUSINESS_TIMEZONE

DUE_SOON_DAYS = 2           # P01
STALL_DAYS = 7              # P07
P03_MIN_MEMBERS = 3
P03_RATIO = 2.0
P03_MIN_GAP = 3
_CLOSED = frozenset({'completed', 'cancelled'})
_OPEN = frozenset({'backlog', 'unstarted', 'started'})
# Rule có đối tượng là MỘT Work Item → các rủi ro của cùng Work Item được gộp thành một nhóm (một thẻ, một lượt phân
# tích). Rule khác (P03: cấp dự án) giữ phạm vi riêng.
WORK_ITEM_RULES = frozenset({'P01', 'P02', 'P07'})
SEVERITY_RANK = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}


def group_key(rule: str, subject_id: str) -> str:
    """Khóa nhóm cảnh báo: mọi rule theo Work Item của cùng Work Item chung một khóa; rule khác giữ khóa riêng."""
    return f'WI:{subject_id}' if rule in WORK_ITEM_RULES else f'{rule}:{subject_id}'


def group_fingerprint(risk_fingerprints: dict[str, str]) -> str:
    """Fingerprint của nhóm từ fingerprint TỪNG rủi ro (rule → fp). Một rủi ro → chính fingerprint đó (dữ liệu/job/
    dependency tạo trước khi gộp nhóm vẫn khớp); nhiều rủi ro → hash canonical của các cặp (rule, fp)."""
    if len(risk_fingerprints) == 1:
        return next(iter(risk_fingerprints.values()))
    blob = json.dumps(sorted(risk_fingerprints.items()), ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Finding:
    rule: str
    subject_id: str
    severity: str                       # HIGH | MEDIUM | LOW
    title: str
    evidence: dict[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    fingerprint: str = ''


def fingerprint(rule: str, subject: str, fields: dict[str, Any]) -> str:
    blob = json.dumps({'rule': rule, 'subject': subject, 'fields': fields}, sort_keys=True, ensure_ascii=False,
                      default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _open(item: dict) -> bool | None:
    """True mở, False đóng, None = thiếu state_group → abstain."""
    group = (item.get('state_group') or '').strip().lower()
    if not group:
        return None
    if group in _CLOSED:
        return False
    return True if group in _OPEN else None


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _assignees(item: dict) -> list | None:
    """Danh sách assignee ĐÃ xác nhận, hoặc None = chưa đủ dữ liệu (thiếu/null/sai kiểu, hoặc DTO đánh dấu
    assignees_known=False vì nguồn không trả `assignees`)."""
    if item.get('assignees_known') is False:
        return None
    value = item.get('assignee_ids')
    return value if isinstance(value, list) else None


def detect(work_items: list[dict], members: list[dict], *, now: datetime) -> list[Finding]:
    return evaluate(work_items, members, now=now)[0]


def evaluate(work_items: list[dict], members: list[dict], *,
             now: datetime) -> tuple[list[Finding], set[tuple[str, str]]]:
    """(findings = MATCH, unknown = {(rule, subject)} chưa đủ dữ liệu để kết luận). Mọi (rule, subject) còn lại là
    NO_MATCH đã xác minh (hoặc đối tượng không còn trong snapshot) → store được phép resolve. UNKNOWN thì KHÔNG."""
    today = now.astimezone(BUSINESS_TIMEZONE).date()
    out: list[Finding] = []
    unknown: set[tuple[str, str]] = set()
    for w in work_items:
        if _open(w) is None:                       # thiếu/lạ state_group: không biết mở hay đóng
            unknown.update((rule, w['work_item_id']) for rule in ('P01', 'P02', 'P07'))
    open_items = [w for w in work_items if _open(w) is True]
    for w in open_items:
        wid = w['work_item_id']
        title = (w.get('title') or '')[:120]
        due = _date(w.get('due_date'))
        if due is None and w.get('due_date'):
            unknown.add(('P01', wid))              # có due_date nhưng không đọc được
        if due is not None and due <= today + timedelta(days=DUE_SOON_DAYS):
            overdue = due < today
            fields = {'due_date': due.isoformat(), 'state_group': w.get('state_group'), 'priority': w.get('priority'),
                      'overdue': overdue}
            out.append(Finding('P01', wid, 'HIGH' if overdue else 'MEDIUM',
                               f'{"Quá hạn" if overdue else "Sắp đến hạn"}: {title}',
                               {**fields, 'days': (due - today).days}, (wid,), fingerprint('P01', wid, fields)))
        assignees = _assignees(w)
        if assignees is None:
            unknown.add(('P02', wid))
        elif not assignees:
            fields = {'assignee_ids': [], 'state_group': w.get('state_group'), 'priority': w.get('priority'),
                      'title': title, 'due_date': w.get('due_date')}
            out.append(Finding('P02', wid, 'MEDIUM', f'Chưa có người phụ trách: {title}', fields, (wid,),
                               fingerprint('P02', wid, fields)))
        updated = w.get('updated_at')
        if (w.get('state_group') or '').lower() == 'started' and updated:
            try:
                age = (now - datetime.fromisoformat(str(updated).replace('Z', '+00:00'))).days
            except ValueError:
                age = None
            if age is None:
                unknown.add(('P07', wid))
            elif age > STALL_DAYS:
                fields = {'updated_at': str(updated)[:10], 'state_group': 'started'}
                out.append(Finding('P07', wid, 'LOW', f'Lâu không cập nhật ({age} ngày): {title}',
                                   {**fields, 'age_days': age}, (wid,), fingerprint('P07', wid, fields)))
        elif (w.get('state_group') or '').lower() == 'started':
            unknown.add(('P07', wid))              # started nhưng thiếu updated_at
    eligible = [m['member_id'] for m in members if m.get('eligible') and m.get('status') == 'active']
    p03_subject = (work_items[0].get('project_id') if work_items else None) or 'project'
    # P03 cần workload đầy đủ: một việc chưa rõ mở/đóng hoặc việc mở chưa rõ assignee → không kết luận được.
    if len(eligible) >= P03_MIN_MEMBERS and (
            any(_open(w) is None for w in work_items) or any(_assignees(w) is None for w in open_items)):
        unknown.add(('P03', p03_subject))
    elif len(eligible) >= P03_MIN_MEMBERS:
        counts = {mid: 0 for mid in eligible}
        for w in open_items:
            for mid in w.get('assignee_ids') or []:
                if mid in counts:
                    counts[mid] += 1
        med = statistics.median(counts.values())
        top_id, top = max(sorted(counts.items()), key=lambda kv: kv[1])
        if top >= P03_RATIO * med and top - med >= P03_MIN_GAP:
            fields = {'counts': dict(sorted(counts.items())), 'median': med}
            pid = p03_subject
            out.append(Finding('P03', pid, 'MEDIUM', 'Chênh lệch số việc đang mở giữa các thành viên',
                               {**fields, 'max_member_id': top_id, 'max_open': top},
                               tuple(sorted(counts)), fingerprint('P03', pid, fields)))
    return out, unknown
