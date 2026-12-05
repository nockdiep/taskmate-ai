"""WI-03.1 — kiểm chứng kết quả phân tích nền (Proactive Agent evidence grounding).

Agent nền kết thúc câu trả lời bằng MỘT khối JSON có cấu trúc (```json {...}```). Backend KHÔNG tin văn bản: mỗi kết
luận được đối chiếu với dữ liệu Agent đã THỰC SỰ đọc trong run (observed_records, tool_calls, Recommendation F03 đã
nhận). Nội dung hiển thị do backend dựng từ claim ĐÃ xác minh (render) — văn bản tự do của LLM không bao giờ hiển thị.
Không gọi LLM, không đọc Plane, không đổi Agent core — chỉ đọc AgentGraphState sau khi run kết thúc.
Nhóm cảnh báo (nhiều rủi ro của cùng Work Item): kiểm chứng theo các rule của nhóm (alert_rules / risk_evidence).

Kết luận (conclusion):
- STAFFING_RECOMMENDATION: BẮT BUỘC Recommendation F03 của CHÍNH run này, đúng project, gắn đúng Work Item
  (work_item_ref có → phải khớp; chỉ khi KHÔNG có mới đối chiếu title đã truyền F03, title mơ hồ → abstain), có ít
  nhất một candidate đủ điều kiện KÈM evidence F03 lồng của chính candidate đó, và claim dẫn evidence đó.
- DUPLICATE_WORK: cả hai Work Item đã đọc, cùng project, khác ID, tiêu đề tương đồng (không cần F03).
- NO_ACTION_NEEDED: thuộc tính Work Item đã đọc cho thấy điều kiện của rule không còn (nhóm: của MỌI rủi ro).
- REVIEW_DEADLINE (P01): đã đọc chi tiết Work Item trong run, còn mở (NOT_COMPLETED) và hạn đã qua.
- REVIEW_PROGRESS (P07): đã đọc chi tiết Work Item trong run và nó VẪN ở nhóm started (điều kiện "đang làm lâu không
  cập nhật" còn đúng); số ngày lấy từ dữ kiện detector. Khuyến nghị hiển thị là câu cố định do backend dựng.
- ACTION_PLAN: phương án xử lý do Agent TỰ lập theo tình huống (1–4 phương án: tiêu đề, các bước, lợi ích, rủi ro,
  bằng chứng; phương án khuyến nghị). Backend KHÔNG chấm nội dung, chỉ kiểm chứng căn cứ: mỗi phương án phải dẫn bằng
  chứng, MỌI bằng chứng là ID đã đọc trong run (hoặc gợi ý / evidence F03 của chính run); người được nêu trong phương án
  phải là ứng viên F03 có evidence của run; rule theo Work Item → phải dẫn chính Work Item đích. Hiển thị kèm nhãn "đề
  xuất của AI" — không phải dữ kiện.
- OTHER_RECOMMENDATION: nội dung khuyến nghị tự do KHÔNG kiểm chứng được → abstain (chỉ hiển thị dữ kiện đã xác minh).
- INSUFFICIENT_EVIDENCE: abstain.
"""
from __future__ import annotations

import json
import re
import unicodedata
from shared.models import BUSINESS_TIMEZONE
from agent.routing import completion_status_of, due_status
from typing import Any

from proactive.detectors import WORK_ITEM_RULES

CONCLUSIONS = ('STAFFING_RECOMMENDATION', 'DUPLICATE_WORK', 'OTHER_RECOMMENDATION', 'NO_ACTION_NEEDED', 'REVIEW_DEADLINE',
               'REVIEW_PROGRESS', 'ACTION_PLAN', 'INSUFFICIENT_EVIDENCE')
PLAN_MAX_OPTIONS = 4
PLAN_MAX_STEPS = 8
ABSTAIN = 'INSUFFICIENT_EVIDENCE'
DUPLICATE_MIN_SIMILARITY = 0.6
_CLOSED = frozenset({'completed', 'cancelled'})
_BLOCK = re.compile(r'```(?:json)?\s*(\{.*?\})\s*```', re.S)


def parse_analysis(text: str) -> dict[str, Any] | None:
    """Claim trong khối ```json``` CUỐI của câu trả lời; thiếu/hỏng → None. Văn bản quanh khối bị bỏ qua."""
    blocks = list(_BLOCK.finditer(text or ''))
    if not blocks:
        return None
    try:
        obj = json.loads(blocks[-1].group(1))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _norm(text: str | None) -> str:
    return ' '.join(unicodedata.normalize('NFC', text or '').casefold().split())


def _tokens(text: str | None) -> set[str]:
    return {t for t in re.findall(r'\w+', _norm(text)) if len(t) > 1}


def title_similarity(a: str | None, b: str | None) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def _args(call: Any) -> dict[str, Any]:
    try:
        return json.loads(call.args_key.split(':', 1)[1])
    except (IndexError, ValueError):
        return {}


class _Run:
    """Dữ liệu đã đọc của run, giới hạn đúng project của alert."""

    def __init__(self, state: Any, project_id: str):
        self.state = state
        self.project_id = project_id
        self.records = list(state.observed_records.values())

    def find(self, kind: str, source_id: str) -> tuple[Any | None, bool]:
        """(record trong project, có record cùng ID ở project khác không)."""
        same = [r for r in self.records if r.kind == kind and r.source_id == source_id]
        here = next((r for r in same if r.project_id == self.project_id), None)
        return here, here is None and bool(same)

    def observed_ids(self) -> set[str]:
        return {r.source_id for r in self.records if r.project_id == self.project_id}

    def work_items_titled(self, norm_title: str) -> set[str]:
        return {r.source_id for r in self.records if r.kind == 'WORK_ITEM' and r.project_id == self.project_id
                and _norm(r.name) == norm_title}

    def f03_recommendation(self, rid: str) -> tuple[Any | None, str | None]:
        """Recommendation F03 do recommend_assignees CỦA RUN NÀY trả về (đúng project) → (rec, title đã truyền)."""
        st = self.state
        calls = {c.call_id: c for c in st.tool_calls
                 if c.tool_contract == 'recommend_assignees' and c.run_id == st.run_id
                 and c.status in ('SUCCESS', 'INCOMPLETE')}
        produced = any(o.call_id in calls and rid in o.source_ids and o.status != 'ERROR'
                       and _args(calls[o.call_id]).get('project_id') == self.project_id for o in st.observations)
        if not produced:
            return None, None
        rec = st.item_recommendations.get(rid)
        if rec is None and st.recommendation is not None and st.recommendation.recommendation_id == rid:
            rec = st.recommendation
        return rec, st.item_recommendation_titles.get(rid)


def alert_rules(alert: dict[str, Any]) -> list[str]:
    """Các rule của cảnh báo / nhóm cảnh báo (nhóm theo Work Item có thể gồm P01, P02, P07)."""
    return [r['rule'] for r in alert.get('risks') or [] if r.get('rule')] or [alert['rule']]


def risk_evidence(alert: dict[str, Any], rule: str) -> dict[str, Any]:
    """Dữ kiện detector của ĐÚNG rủi ro `rule` trong cảnh báo / nhóm (không có → {})."""
    for r in alert.get('risks') or []:
        if r.get('rule') == rule:
            return (r.get('evidence') or {}).get('evidence') or {}
    return ((alert.get('evidence') or {}).get('evidence') or {}) if alert.get('rule') == rule else {}


def _facts(record: Any | None) -> dict[str, Any] | None:
    if record is None:
        return None
    a = record.attrs
    return {'work_item_id': record.source_id, 'title': record.name, 'state_group': a.get('state_group'),
            'assignee_ids': list(a.get('assignee_ids') or []), 'priority': a.get('priority'),
            'due_date': a.get('due_date')}


def _abstain(reason: str, requested: str | None, target: Any | None) -> dict[str, Any]:
    out = {'conclusion': ABSTAIN, 'reason': reason}
    if requested and requested != ABSTAIN:
        out['requested_conclusion'] = requested
    if target is not None:
        out['facts'] = _facts(target)
    return out


def verify(alert: dict[str, Any], state: Any, claim: dict[str, Any], *,
           backend_staffing: bool = False) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    """→ (claim đã xác minh kèm dữ liệu hiển thị | None, evidence_refs đã xác minh, mã lỗi). Lỗi → không READY.

    Abstain (INSUFFICIENT_EVIDENCE) là kết quả hợp lệ: claim gồm `reason` và chỉ dữ kiện đã xác minh.
    backend_staffing=True: claim do backend dựng từ answer_recommendation_id (Agent core đã thay văn bản LLM bằng tóm
    tắt F03) — không chọn một người; giữ các candidate có evidence F03."""
    run = _Run(state, alert['project_id'])
    rules = alert_rules(alert)
    conclusion = claim.get('conclusion')
    if conclusion not in CONCLUSIONS:
        return None, [], ['UNKNOWN_CONCLUSION']
    raw_refs = claim.get('evidence_refs') or []
    if not isinstance(raw_refs, list) or not all(isinstance(r, str) for r in raw_refs):
        return None, [], ['MALFORMED_EVIDENCE']
    refs = list(dict.fromkeys(raw_refs))
    observed = run.observed_ids()

    if conclusion != 'STAFFING_RECOMMENDATION' and any(claim.get(k) for k in ('member_id', 'member_ids', 'assignee_id')):
        return None, [], ['STAFFING_WITHOUT_F03']   # chỉ định người phải đi qua STAFFING + F03

    # ---- Work Item đích: rule theo Work Item → đúng đối tượng alert; P03 → một Work Item đã đọc trong project
    rule_wi = alert['rule'] in WORK_ITEM_RULES
    wid = claim.get('work_item_id') or (alert['subject_id'] if rule_wi else None)
    target = None
    if isinstance(wid, str) and wid:
        if rule_wi and wid != alert['subject_id']:
            return None, [], ['WRONG_WORK_ITEM']
        target, elsewhere = run.find('WORK_ITEM', wid)
        if target is None and elsewhere:
            return None, [], ['WRONG_PROJECT']
    elif conclusion not in (ABSTAIN, 'OTHER_RECOMMENDATION') and not (conclusion == 'ACTION_PLAN' and not rule_wi):
        return None, [], ['WRONG_WORK_ITEM']
    if target is None and conclusion not in (ABSTAIN, 'OTHER_RECOMMENDATION') and not (
            conclusion == 'ACTION_PLAN' and not rule_wi and not wid):
        return None, [], ['SUBJECT_NOT_OBSERVED']

    if conclusion in (ABSTAIN, 'OTHER_RECOMMENDATION'):
        # OTHER: nội dung khuyến nghị tự do không kiểm chứng được → abstain; chỉ giữ ID thật sự đã đọc.
        reason = 'AGENT_ABSTAINED' if conclusion == ABSTAIN else 'RECOMMENDATION_NOT_VERIFIABLE'
        return _abstain(reason, conclusion, target), sorted(r for r in refs if r in observed), []

    out: dict[str, Any] = {'conclusion': conclusion, 'work_item_id': wid, 'facts': _facts(target)}
    allowed = set(observed)
    required = {wid} if wid else set()

    if conclusion == 'ACTION_PLAN':
        plan, plan_refs, code = _verify_plan(claim, run, allowed, required_ref=wid if rule_wi else None)
        if code:
            return None, [], [code]
        out.update(plan)
        allowed |= plan_refs
        required |= plan_refs

    if conclusion == 'STAFFING_RECOMMENDATION':
        rid = claim.get('recommendation_id')
        rec, f03_title = run.f03_recommendation(rid) if isinstance(rid, str) and rid else (None, None)
        if rec is None:
            return None, [], ['F03_MISSING']
        if rec.project_id != run.project_id:
            return None, [], ['WRONG_PROJECT']
        if rec.work_item_ref is not None:
            if rec.work_item_ref != wid:              # có work_item_ref → bắt buộc khớp, không fallback title
                return None, [], ['F03_WRONG_WORK_ITEM']
        else:
            if not f03_title or f03_title != _norm(target.name):
                return None, [], ['F03_WRONG_WORK_ITEM']
            if run.work_items_titled(f03_title) != {wid}:   # title trùng nhiều Work Item đã đọc → không gắn được
                return _abstain('F03_BINDING_AMBIGUOUS', conclusion, target), sorted({wid} & observed), []
        by_id = {c.member_id: c for c in rec.candidates}
        if not by_id:
            return None, [], ['CANDIDATE_EMPTY']
        if backend_staffing:
            members = [mid for mid, c in by_id.items() if c.evidence_work_item_ids or c.skill_evidence_refs]
        else:
            members = [claim.get('member_id')]
        if not members:
            return None, [], ['CANDIDATE_EVIDENCE_MISSING']
        candidates = []
        for mid in members:
            cand = by_id.get(mid) if isinstance(mid, str) else None
            if cand is None or mid not in rec.eligible_member_ids:
                return None, [], ['CANDIDATE_NOT_ELIGIBLE']
            seen = [r for r in run.records if r.kind == 'MEMBER' and r.source_id == mid]
            if seen and not any(r.project_id == run.project_id and r.attrs.get('eligible') is True
                                and r.attrs.get('status') == 'active' for r in seen):
                return None, [], ['CANDIDATE_NOT_ELIGIBLE']   # dữ liệu đã đọc mâu thuẫn với F03
            nested = list(cand.evidence_work_item_ids) + list(cand.skill_evidence_refs)
            if not nested:
                return None, [], ['CANDIDATE_EVIDENCE_MISSING']
            allowed |= set(nested)                    # evidence lồng của ĐÚNG candidate
            cited = nested if backend_staffing else [r for r in refs if r in nested]
            if not cited:
                return None, [], ['CANDIDATE_EVIDENCE_MISSING']   # claim không dẫn evidence hỗ trợ candidate
            required |= set(cited)
            candidates.append({'member_id': mid, 'display_name': cand.display_name, 'rank': cand.rank,
                               'fit_level': cand.fit_level.value, 'evidence': sorted(cited)})
        if not backend_staffing and rid not in refs:
            return None, [], ['EVIDENCE_MISSING']
        allowed.add(rid)
        required.add(rid)
        out.update(recommendation_id=rid, member_ids=members, candidates=candidates,
                   f03_data_complete=rec.data_complete, f03_limitations=list(rec.limitations))

    elif conclusion == 'DUPLICATE_WORK':
        dup = claim.get('duplicate_of')
        other, elsewhere = run.find('WORK_ITEM', dup) if isinstance(dup, str) and dup else (None, False)
        if other is None or dup == wid:
            return None, [], ['WRONG_PROJECT' if elsewhere else 'DUPLICATE_NOT_SUPPORTED']
        similarity = title_similarity(target.name, other.name)
        if similarity < DUPLICATE_MIN_SIMILARITY:
            return None, [], ['DUPLICATE_NOT_SUPPORTED']   # ID có thật nhưng không chứng minh trùng
        required.add(dup)
        out.update(duplicate_of=dup, duplicate_facts=_facts(other), similarity=round(similarity, 2))

    elif conclusion == 'REVIEW_DEADLINE':
        detail = any(c.run_id == state.run_id and c.call_id == target.call_id
                     and c.tool_contract == 'get_work_item' and c.status == 'SUCCESS' and c.complete
                     for c in state.tool_calls)
        if ('P01' not in rules or wid not in refs or not detail
                or completion_status_of(target.attrs.get('state_group')) != 'NOT_COMPLETED'
                or due_status(target.attrs.get('due_date'), target.observed_at.astimezone(BUSINESS_TIMEZONE).date())
                != 'DATE_PASSED'):
            return None, [], ['DEADLINE_NOT_VERIFIED']
    elif conclusion == 'REVIEW_PROGRESS':
        detail = any(c.run_id == state.run_id and c.call_id == target.call_id
                     and c.tool_contract == 'get_work_item' and c.status == 'SUCCESS' and c.complete
                     for c in state.tool_calls)
        if ('P07' not in rules or wid not in refs or not detail
                or (target.attrs.get('state_group') or '').lower() != 'started'):
            return None, [], ['PROGRESS_NOT_VERIFIED']
        ev = risk_evidence(alert, 'P07')
        age = ev.get('age_days')
        out.update(age_days=age if isinstance(age, int) else None,
                   last_update=ev.get('updated_at') if isinstance(ev.get('updated_at'), str) else None)
    elif conclusion == 'NO_ACTION_NEEDED':
        if not all(_condition_cleared(rule, target.attrs) for rule in rules):   # nhóm: MỌI rủi ro đã hết
            return None, [], ['CONDITION_NOT_CLEARED']

    if [r for r in refs if r not in allowed]:
        return None, [], ['EVIDENCE_NOT_OBSERVED']
    return out, sorted(required | {r for r in refs if r in allowed}), []


def _text(value: Any, limit: int) -> str | None:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _verify_plan(claim: dict[str, Any], run: '_Run', observed: set[str], *,
                 required_ref: str | None) -> tuple[dict[str, Any], set[str], str | None]:
    """Kiểm chứng CĂN CỨ của ACTION_PLAN (không chấm nội dung). → (plan đã làm sạch, refs, mã lỗi | None)."""
    options = claim.get('options')
    if not isinstance(options, list) or not 1 <= len(options) <= PLAN_MAX_OPTIONS:
        return {}, set(), 'PLAN_MALFORMED'
    st = run.state
    rids = {rid for o in st.observations if o.tool_contract == 'recommend_assignees' for rid in o.source_ids}
    staff: dict[str, set[str]] = {}
    staff_wi: dict[str, set[str]] = {}         # evidence Work Item (F03) của từng ứng viên — để theo dõi P06
    f03_refs: set[str] = set()
    for rid in rids:
        rec, _ = run.f03_recommendation(rid)
        if rec is None or rec.project_id != run.project_id:
            continue
        f03_refs.add(rid)
        for c in rec.candidates:
            nested = set(c.evidence_work_item_ids) | set(c.skill_evidence_refs)
            if nested and c.member_id in rec.eligible_member_ids:
                staff.setdefault(c.member_id, set()).update(nested)
                staff_wi.setdefault(c.member_id, set()).update(c.evidence_work_item_ids)
                f03_refs |= nested
    allowed = observed | f03_refs
    clean, refs_all = [], set()
    for o in options:
        if not isinstance(o, dict):
            return {}, set(), 'PLAN_MALFORMED'
        title = _text(o.get('title'), 200)
        steps = o.get('steps')
        refs = o.get('evidence_refs')
        members = o.get('member_ids') or []
        if (not title or not isinstance(steps, list) or not 1 <= len(steps) <= PLAN_MAX_STEPS
                or not all(_text(x, 300) for x in steps) or not isinstance(refs, list) or not refs
                or not all(isinstance(r, str) for r in refs) or not isinstance(members, list)):
            return {}, set(), 'PLAN_MALFORMED'
        if any(r not in allowed for r in refs):
            return {}, set(), 'EVIDENCE_NOT_OBSERVED'
        if any(not isinstance(m, str) or m not in staff for m in members):
            return {}, set(), 'STAFFING_WITHOUT_F03'      # nêu người cụ thể phải dựa trên F03 có evidence của run
        proposal = None
        if o.get('proposal') is not None:
            proposal, code = _verify_option_proposal(o['proposal'], run, staff, refs)
            if code:
                return {}, set(), code
        clean.append({'title': title, 'steps': [_text(x, 300) for x in steps],
                      'benefits': _text(o.get('benefits'), 400), 'risks': _text(o.get('risks'), 400),
                      'evidence_refs': sorted(dict.fromkeys(refs)), 'member_ids': list(dict.fromkeys(members)),
                      **({'proposal': proposal} if proposal else {})})
        refs_all |= set(refs)
    if required_ref and required_ref not in refs_all and required_ref not in (claim.get('evidence_refs') or []):
        return {}, set(), 'EVIDENCE_MISSING'           # phương án phải dựa trên chính Work Item của cảnh báo
    chosen = claim.get('recommended_option')
    if not isinstance(chosen, int) or isinstance(chosen, bool) or not 0 <= chosen < len(clean):
        return {}, set(), 'PLAN_MALFORMED'
    # B3 (P06): căn cứ của phương án — Work Item đã đọc trong project được dẫn (phương án + claim + đích đề xuất) và
    # evidence F03 của mọi người được nêu/được đề xuất giao. Dùng cho dependency_keys; không hiển thị.
    cited = refs_all | {r for r in claim.get('evidence_refs') or [] if isinstance(r, str)}
    cited |= {o['proposal']['work_item_id'] for o in clean if o.get('proposal')}
    wi_refs = sorted(r for r in cited if run.find('WORK_ITEM', r)[0] is not None)
    people = {m for o in clean for m in o['member_ids']} | {
        o['proposal']['assignee_id'] for o in clean if (o.get('proposal') or {}).get('operation') == 'ASSIGN'}
    return ({'situation': _text(claim.get('situation'), 600), 'options': clean, 'recommended_option': chosen,
             'work_item_refs': wi_refs,
             'member_evidence': {m: sorted(staff_wi.get(m, ())) for m in sorted(people)}},
            refs_all, None)


_PRIORITIES = ('urgent', 'high', 'medium', 'low', 'none')


def _verify_option_proposal(raw: Any, run: '_Run', staff: dict[str, set[str]],
                            option_refs: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    """Đề xuất có cấu trúc mà Agent TỰ gắn vào một phương án (ASSIGN người phụ trách / UPDATE hạn, ưu tiên). Chỉ kiểm
    căn cứ: Work Item đã đọc trong run (đúng project) và có trong bằng chứng của phương án; người được giao là ứng viên
    F03 có evidence của run và khác người đang phụ trách; UPDATE chỉ due_date (≥ hôm nay) / priority hợp lệ.
    Dữ liệu HIỆN TẠI và quyền được kiểm lại lúc người dùng bấm (backend) và bởi F07 → F06 → F08."""
    from datetime import date as _date
    if not isinstance(raw, dict):
        return None, 'PROPOSAL_MALFORMED'
    op, wid = raw.get('operation'), raw.get('work_item_id')
    target, elsewhere = run.find('WORK_ITEM', wid) if isinstance(wid, str) and wid else (None, False)
    if target is None:
        return None, 'WRONG_PROJECT' if elsewhere else 'PROPOSAL_TARGET_NOT_OBSERVED'
    if wid not in option_refs:
        return None, 'EVIDENCE_MISSING'
    if op == 'ASSIGN':
        member = raw.get('assignee_id')
        if set(raw) - {'operation', 'work_item_id', 'assignee_id'}:
            return None, 'PROPOSAL_MALFORMED'
        if not isinstance(member, str) or member not in staff:
            return None, 'STAFFING_WITHOUT_F03'
        if member in (target.attrs.get('assignee_ids') or []):
            return None, 'PROPOSAL_NO_CHANGE'
        return {'operation': 'ASSIGN', 'work_item_id': wid, 'assignee_id': member}, None
    if op == 'UPDATE_WORK_ITEM':
        fields = {k: v for k, v in raw.items() if k not in ('operation', 'work_item_id')}
        if not fields or set(fields) - {'due_date', 'priority'}:
            return None, 'PROPOSAL_MALFORMED'
        out: dict[str, Any] = {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': wid}
        if 'due_date' in fields:
            try:
                due = _date.fromisoformat(str(fields['due_date']))
            except ValueError:
                return None, 'PROPOSAL_MALFORMED'
            if due < target.observed_at.astimezone(BUSINESS_TIMEZONE).date():
                return None, 'PROPOSAL_DUE_IN_PAST'
            out['due_date'] = due.isoformat()
        if 'priority' in fields:
            if fields['priority'] not in _PRIORITIES:
                return None, 'PROPOSAL_MALFORMED'
            out['priority'] = fields['priority']
        if all(out.get(k) == target.attrs.get(k) for k in fields):
            return None, 'PROPOSAL_NO_CHANGE'
        return out, None
    return None, 'PROPOSAL_MALFORMED'


def _condition_cleared(rule: str, attrs: dict[str, Any]) -> bool:
    """Điều kiện của rule đã hết theo thuộc tính Work Item ĐÃ ĐỌC. Không đủ dữ liệu → False (không kết luận)."""
    group = (attrs.get('state_group') or '').lower()
    if group in _CLOSED:
        return True
    if rule == 'P02':   # WI-03.2: assignees chưa xác minh không chứng minh "đã có người phụ trách"
        return attrs.get('assignees_known') is not False and bool(attrs.get('assignee_ids'))
    if rule == 'P07':
        return bool(group) and group != 'started'
    if rule == 'P01':
        return bool(group) and 'due_date' in attrs and attrs['due_date'] is None
    return False


# ------------------------------------------------------------------ nội dung hiển thị (chỉ từ claim đã xác minh)

_REASON = {
    'AGENT_ABSTAINED': 'Agent nền chưa đủ căn cứ để kết luận.',
    'RECOMMENDATION_NOT_VERIFIABLE': 'Agent nền nêu một khuyến nghị nhưng TaskMate chưa kiểm chứng được nội dung đó, '
                                     'nên không hiển thị khuyến nghị.',
    'F03_BINDING_AMBIGUOUS': 'Gợi ý F03 không gắn chắc chắn được với Work Item này (tiêu đề trùng nhiều Work Item), '
                             'nên không hiển thị gợi ý nhân sự.',
    'BACKEND_UNVERIFIED_READ': 'Còn lần đọc dữ liệu chưa xác minh được, nên chưa kết luận.',
}


def _item(f: dict[str, Any] | None) -> str:
    if not f:
        return ''
    assignees = ', '.join(f['assignee_ids']) or 'chưa có'
    return (f"{f['work_item_id']} «{f['title'] or '—'}» (state_group={f['state_group'] or '—'}, "
            f"người phụ trách: {assignees})")


def render(claim: dict[str, Any]) -> str:
    """Văn bản hiển thị dựng HOÀN TOÀN từ claim đã xác minh (không có văn bản tự do của LLM)."""
    c = claim['conclusion']
    if c == ABSTAIN:
        lines = [_REASON.get(claim.get('reason', ''), _REASON['AGENT_ABSTAINED'])]
        if claim.get('facts'):
            lines.append(f"Dữ kiện đã xác minh: {_item(claim['facts'])}.")
        return '\n'.join(lines)
    head = f"Dữ kiện đã xác minh: {_item(claim['facts'])}."
    if c == 'REVIEW_DEADLINE':
        return (f"{head} Hạn {claim['facts']['due_date']} đã qua. "
                "Nên kiểm tra tiến độ và thống nhất lại hạn xử lý.")
    if c == 'ACTION_PLAN':
        lines = [head] if claim.get('facts') else []
        if claim.get('situation'):
            lines.append(f"Nhận định của AI: {claim['situation']}")
        for i, o in enumerate(claim['options']):
            mark = ' (khuyến nghị)' if i == claim['recommended_option'] else ''
            lines.append(f"Phương án {i + 1}{mark}: {o['title']} — " + '; '.join(o['steps']))
        return '\n'.join(lines)
    if c == 'REVIEW_PROGRESS':
        age = f" {claim['age_days']} ngày" if claim.get('age_days') is not None else ''
        return (f"{head} Việc đang thực hiện nhưng chưa cập nhật{age} (theo dữ liệu đồng bộ). "
                "Nên trao đổi với người phụ trách về tiến độ, vướng mắc và cập nhật trạng thái.")
    if c == 'STAFFING_RECOMMENDATION':
        rows = [f"- {x['display_name']} ({x['member_id']}), hạng {x['rank']}, mức phù hợp {x['fit_level']}; "
                f"bằng chứng F03: {', '.join(x['evidence'])}" for x in claim['candidates']]
        note = '' if claim['f03_data_complete'] else '\nLưu ý: F03 báo dữ liệu chưa đầy đủ.'
        return (f"{head}\nGợi ý phụ trách theo F03 ({claim['recommendation_id']}) — chỉ là gợi ý, chưa giao việc:\n"
                + '\n'.join(rows) + note)
    if c == 'DUPLICATE_WORK':
        return (f"{head}\nCó thể trùng với {_item(claim['duplicate_facts'])} "
                f"(độ tương đồng tiêu đề {claim['similarity']}).")
    return f"{head}\nĐiều kiện cảnh báo không còn theo dữ liệu đã đọc; không cần can thiệp."   # NO_ACTION_NEEDED


__all__ = ['CONCLUSIONS', 'parse_analysis', 'verify', 'render', 'title_similarity', 'alert_rules', 'risk_evidence']
