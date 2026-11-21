"""Agent F05 MOCK — Chat-to-Work theo luật (KHÔNG gọi LLM), thay chỗ LangGraph Agent của nhánh Agent.

Mục đích: ghép luồng UI → Agent → ProposedAction → F07 → F06 → F07 → F08 để demo. Hành vi bám §3.1/§4.3/§4.4:
- Chỉ có READ tool (PlaneReader) + recommend_assignees (F03). KHÔNG có writer, không ghi Plane.
- Không suy diễn priority/deadline/Cycle nếu người dùng không nói; thiếu tiêu đề → hỏi lại.
- Assignee chỉ định rõ và duy nhất → giữ nguyên (không thay bằng top-1 F03); trùng tên/không tìm thấy → hỏi lại.
- Không chỉ định assignee → gọi F03 lấy tối đa 3 gợi ý; người duyệt chọn ở màn hình Review.
- Đọc thiếu trang → không kết luận "không trùng" (dừng READ_FAILED).
- Ngân sách: ToolBudget.for_run (15 tool call/run).
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Literal

from shared.hashing import compute_payload_hash
from shared.models import (
    ActionStatus,
    AssignmentResolution,
    Clarification,
    CreateWorkItemPayload,
    DuplicateCandidate,
    EventType,
    EvidenceRef,
    F05Result,
    Intent,
    MemberSummary,
    Operation,
    PaginatedResult,
    Priority,
    ProposedAction,
    Recommendation,
    RecommendAssigneesInput,
    SourceFeature,
    StopReason,
    ToolBudget,
    ToolObservation,
    WaitState,
    WorkItemDraft,
)

from .ports import PlaneReader, Recommender, business_today
from .text import fold, tokens

AGENT_VERSION = 'mock-f05-rules-v0'
MAX_TITLE = 200
NONE_VALUE = '__none__'

ClarifyKind = Literal['ASSIGNEE_AMBIGUOUS', 'ASSIGNEE_NOT_FOUND', 'MISSING_TITLE', 'CYCLE_NOT_FOUND', 'DUPLICATE']


@dataclass(frozen=True)
class ClarifyOption:
    value: str
    label: str


@dataclass
class PendingClarification:
    """Câu hỏi lại đang chờ người dùng trả lời (WAIT_USER). Lưu ở server session, không ở UI."""
    kind: ClarifyKind
    question: str
    options: list[ClarifyOption]
    original_text: str
    overrides: dict[str, Any]
    model: Clarification


@dataclass
class AgentContext:
    project_id: str
    requester_member_id: str
    thread_id: str
    message_id: str


@dataclass
class AgentRun:
    run_id: str
    intent: Intent
    budget: ToolBudget
    reply: str = ''
    action: ProposedAction | None = None
    f05: F05Result | None = None
    recommendation: Recommendation | None = None
    clarification: PendingClarification | None = None
    observations: list[ToolObservation] = field(default_factory=list)
    stop_reason: StopReason | None = None
    wait_state: WaitState = WaitState.NONE
    events: list[tuple[EventType, dict]] = field(default_factory=list)


class _Stop(Exception):
    def __init__(self, reason: StopReason, message: str) -> None:
        self.reason = reason
        super().__init__(message)


# ----------------------------------------------------------------------------- phân tích câu (luật mock)

_WRITE_HINTS = ('tao ', 'them task', 'them viec', 'them cong viec', 'lap task', 'giao cho', 'giao ')
_READ_HINTS = ('tinh hinh', 'trang thai', 'bao nhieu', 'danh sach', 'liet ke', 'xem ', 'tom tat', '?')
_QUOTE = re.compile(r'[“"«]([^”"»\n]{3,200})[”"»]')
_LEAD = re.compile(r'^\s*(?:hãy\s+|làm ơn\s+|giúp\s+(?:tôi|mình|em)\s+)?(?:tạo|thêm|lập)\s+'
                   r'(?:giúp\s+(?:tôi|mình|em)\s+)?(?:(?:một|1)\s+)?'
                   r'(?:task|việc|công việc|đầu việc|work item|item)?\s*(?:mới\s+)?(?:để\s+|về\s+|là\s+|:\s*)?',
                   re.I)
# "giao cho X làm/phụ trách <việc>" → bỏ từ đệm; "giao cho X <động từ> <việc>" → giữ động từ trong tiêu đề.
_ACTION_VERBS = (r'viết|thực hiện|xử lý|kiểm tra|soạn|chuẩn bị|sửa|rà soát|thiết kế|cập nhật|tạo|tối ưu|tích hợp|'
                 r'hoàn thiện|bổ sung|test|dựng|cài|nghiên cứu')
_GIAO_LEAD = re.compile(rf'^\s*giao\s+(?:cho\s+)?(?P<name>.+?)\s+(?:(?:làm|phụ trách)\s+(?P<rest>.+)'
                        rf'|(?P<rest2>(?:{_ACTION_VERBS})\s+.+))$', re.I | re.S)
_CUT = re.compile(r'\s*(?:[,;\n]|\.(?:\s|$)|\s(?:giao(?:\s+cho)?|ưu tiên|deadline|trước ngày|so sánh)\s'
                  r'|\shạn\s+(?:chót\s+)?(?:ngày\s+)?(?:\d|hôm nay|ngày mai|ngày kia|thứ|chủ nhật)'
                  r'|\s(?:vào|trong|thuộc)\s+(?:sprint|cycle)\b)', re.I)
_ASSIGNEE = re.compile(r'giao\s+(?:cho\s+)?(?P<name>[^,;.\n]+?)(?=\s*(?:[,;.\n]|$)|\s+(?:làm|phụ trách|ưu tiên|hạn|'
                       r'deadline|vào|trong|so sánh|' + _ACTION_VERBS + r')\b)', re.I)
_SELF = {'tôi', 'mình', 'em', 'bản thân', 'chính tôi', 'chính mình', 'tớ'}
_PRIORITY = [(r'khong uu tien', Priority.NONE), (r'uu tien thap|khong gap|priority low', Priority.LOW),
             (r'khan cap|urgent|cuc gap', Priority.URGENT), (r'uu tien cao|gap|quan trong|priority high', Priority.HIGH),
             (r'uu tien trung binh|binh thuong|priority medium', Priority.MEDIUM)]
# Chỉ nhận ngày đứng NGAY sau từ chỉ hạn chót ("hạn", "hạn chót", "deadline", "trước", "trước ngày", "đến hạn"…).
# Chuỗi dạng ngày ở chỗ khác (vd. tỷ lệ "16/9" trong tiêu đề) không phải deadline (§4.3: không suy diễn deadline).
_DEADLINE = r'\b(?:han(?:\s+chot)?|deadline|truoc)\b\s*:?\s*(?:(?:la|den|vao|ngay)\b\s*:?\s*)*'
_DATE = re.compile(_DEADLINE + r'(\d{1,2})[/-](\d{1,2})(?:[/-](\d{4}|\d{2}))?(?![\w/-])')
_REL = re.compile(_DEADLINE + r'(hom nay|ngay mai|ngay kia|thu hai|thu ba|thu tu|thu nam|thu sau|thu bay|chu nhat)\b')
_WEEKDAY = {'thu hai': 0, 'thu ba': 1, 'thu tu': 2, 'thu nam': 3, 'thu sau': 4, 'thu bay': 5, 'chu nhat': 6}
_CYCLE = re.compile(r'(?:vao|trong|thuoc|gan)\s+(?:cycle|sprint)\s*(?P<x>[a-z0-9 ]{1,20}?)'
                    r'(?=$|[,;.]|\s+(?:giao|uu tien|han|deadline))')
_CANCEL = {'huy', 'thoi', 'bo qua', 'khong tao', 'cancel'}


def classify(text: str) -> Intent:
    t = fold(text)
    if any(h in f'{t} ' for h in _WRITE_HINTS) and not t.startswith(('xem ', 'liet ke')):
        return Intent.CHAT_TO_WORK
    if any(h in t for h in _READ_HINTS):
        return Intent.READ_ONLY
    return Intent.OTHER


def parse_request(text: str, *, today: date) -> dict[str, Any]:
    """Trích trường từ câu yêu cầu. Trường không nêu rõ → None (không suy diễn)."""
    out: dict[str, Any] = {'title': None, 'assignee_text': None, 'self_assign': False, 'priority': None,
                           'due_date': None, 'due_error': None, 'cycle_text': None, 'compare': False}
    raw = text.strip()
    t = fold(raw)
    m = _GIAO_LEAD.match(raw)
    if m:
        out['assignee_text'] = m.group('name').strip()
        body = m.group('rest') or m.group('rest2')
    else:
        a = _ASSIGNEE.search(raw)
        if a:
            out['assignee_text'] = a.group('name').strip()
        body = _LEAD.sub('', raw, count=1)
    q = _QUOTE.search(raw)
    if q:
        title = q.group(1).strip()
    else:
        cut = _CUT.search(body)
        title = (body[:cut.start()] if cut else body).strip(' :-–')
    if title and fold(title) not in ('task', 'viec', 'cong viec', ''):
        out['title'] = (title[0].upper() + title[1:])[:MAX_TITLE]
    if out['assignee_text'] and out['assignee_text'].lower() in _SELF:
        out['self_assign'], out['assignee_text'] = True, None
    for pattern, prio in _PRIORITY:
        if re.search(rf'(?<![a-z]){pattern}(?![a-z])', t):
            out['priority'] = prio
            break
    # A quoted title is literal text, even when it contains a deadline phrase.
    deadline_text = fold(raw[:q.start()] + ' ; ' + raw[q.end():]) if q else t
    d = _DATE.search(deadline_text)
    if d:
        day, month = int(d.group(1)), int(d.group(2))
        year = int(d.group(3)) if d.group(3) else today.year
        year = year + 2000 if year < 100 else year
        try:
            out['due_date'] = date(year, month, day)
        except ValueError:
            out['due_error'] = '/'.join(g for g in d.groups() if g)
    else:
        r = _REL.search(deadline_text)
        if r:
            w = r.group(1)
            if w in _WEEKDAY:
                out['due_date'] = today + timedelta(days=(_WEEKDAY[w] - today.weekday()) % 7)
            else:
                out['due_date'] = today + timedelta(days={'hom nay': 0, 'ngay mai': 1, 'ngay kia': 2}[w])
    c = _CYCLE.search(t)
    if c:
        out['cycle_text'] = c.group('x').strip()
    out['compare'] = 'so sanh' in t
    return out


_HONORIFICS = {'anh', 'chi', 'em', 'ban', 'co', 'chu', 'bac', 'ong', 'ba', 'thay'}


def resolve_member(name: str, members: list[MemberSummary]) -> list[MemberSummary]:
    """Tên một từ → so với TÊN GỌI (từ cuối); nhiều từ → mọi từ phải có trong họ tên. Không đoán.
    Kính ngữ đứng đầu ("anh Khoa", "chị Phương") được bỏ khi còn từ phía sau; "Chi"/"Anh" đứng một mình vẫn là tên."""
    want = tokens(name)
    while len(want) > 1 and want[0] in _HONORIFICS:
        want = want[1:]
    if not want:
        return []
    exact = [m for m in members if tokens(m.display_name) == want]
    if exact:
        return exact
    if len(want) == 1:
        return [m for m in members if tokens(m.display_name)[-1:] == want]
    return [m for m in members if set(want) <= set(tokens(m.display_name))]


# ----------------------------------------------------------------------------- agent

class MockF05Agent:
    def __init__(self, reader: PlaneReader, recommender: Recommender) -> None:
        self._r = reader            # READ-only: Agent không có tham chiếu tới writer
        self._f03 = recommender

    # -------------------------------------------------------------- tool call (đếm ngân sách + observation)

    def _tool(self, run: AgentRun, name: str, fn: Callable[[], Any], now: datetime, why: str = '') -> Any:
        if run.budget.tool_calls_exhausted():
            raise _Stop(StopReason.LIMIT_REACHED, 'Vượt ngân sách 15 lời gọi tool trong một run.')
        run.budget.record_tool_call()
        call_id = f'call-{uuid.uuid4().hex[:10]}'
        run.events.append((EventType.AGENT_TOOL_CALLED, {'tool_contract': name, 'call_id': call_id, 'reason': why,
                                                         'budget_used': run.budget.used_tool_calls}))
        result = fn()
        complete = getattr(result, 'complete', None)
        if isinstance(result, Recommendation):
            complete = result.retrieval_coverage.read_complete
        ids: list[str] = []
        if isinstance(result, PaginatedResult):
            ids = [getattr(x, 'work_item_id', None) or getattr(x, 'member_id', None) or getattr(x, 'id', '')
                   for x in result.items][:20]
        obs = ToolObservation(tool_contract=name, call_id=call_id,
                              status='SUCCESS' if complete is not False else 'INCOMPLETE', observed_at=now,
                              source_ids=ids, complete=complete,
                              summary=f'{len(result.items)} mục' if isinstance(result, PaginatedResult) else 'ok')
        run.observations.append(obs)
        run.events.append((EventType.AGENT_TOOL_RESULT, {'tool_contract': name, 'call_id': call_id,
                                                         'complete': complete, 'status': obs.status,
                                                         'source_ids': ids, 'summary': obs.summary}))
        return result

    # -------------------------------------------------------------- run

    def run(self, text: str, ctx: AgentContext, *, now: datetime,
            overrides: dict[str, Any] | None = None) -> AgentRun:
        run_id = f'run-{uuid.uuid4().hex[:12]}'
        intent = Intent.CHAT_TO_WORK if overrides else classify(text)
        run = AgentRun(run_id=run_id, intent=intent, budget=ToolBudget.for_run(run_id))
        run.events.append((EventType.AGENT_RUN_STARTED, {'intent': intent.value, 'model_version': AGENT_VERSION,
                                                         'prompt_version': 'n/a (mock)'}))
        try:
            if intent == Intent.READ_ONLY:
                run.stop_reason = StopReason.ANSWER_READ_ONLY
            elif intent == Intent.OTHER:
                run.stop_reason = StopReason.ANSWER_READ_ONLY
                run.reply = ('Tôi (agent mock) hiểu các yêu cầu dạng "Tạo task …, giao cho …, ưu tiên …, hạn dd/mm, '
                             'vào Sprint …" hoặc câu hỏi "Tình hình?".')
            else:
                self._chat_to_work(run, text, ctx, overrides or {}, now)
        except _Stop as stop:
            run.stop_reason, run.reply, run.action = stop.reason, str(stop), None
        if run.clarification is not None:
            run.wait_state = WaitState.WAIT_USER
        return run

    def _clarify(self, run: AgentRun, kind: ClarifyKind, question: str, options: list[ClarifyOption], text: str,
                 overrides: dict, missing: list[str], draft: WorkItemDraft | None, now: datetime) -> None:
        model = Clarification(question=question, missing_fields=missing, created_at=now)
        run.clarification = PendingClarification(kind=kind, question=question, options=options, original_text=text,
                                                 overrides=dict(overrides), model=model)
        run.reply = question
        if draft is not None:
            run.f05 = F05Result(project_id=self._pid, natural_language_request=text, extracted_draft=draft,
                                read_complete=False, clarification=model)

    def _chat_to_work(self, run: AgentRun, text: str, ctx: AgentContext, ov: dict, now: datetime) -> None:
        self._pid = pid = ctx.project_id
        today = business_today(now)
        f = parse_request(text, today=today)
        title = ov.get('title') or f['title']
        if not title:
            self._clarify(run, 'MISSING_TITLE', 'Bạn muốn đặt tiêu đề công việc là gì?', [], text, ov, ['title'],
                          None, now)
            return
        if f['due_error']:
            raise _Stop(StopReason.BLOCKED, f'Ngày "{f["due_error"]}" không hợp lệ — hãy nhập lại theo dạng dd/mm.')
        draft_base = dict(title=title, priority=f['priority'], due_date=f['due_date'])

        # ---- assignee (§4.4)
        members_page = self._tool(run, 'list_members', lambda: self._r.list_members(pid), now,
                                  why='Xác định người được giao trong project (READ list_members)')
        members = members_page.items
        assignee_id: str | None = None
        resolution = AssignmentResolution.UNASSIGNED
        if 'assignee_member_id' in ov:
            assignee_id = ov['assignee_member_id']
            resolution = AssignmentResolution.EXPLICIT_RESOLVED if assignee_id else AssignmentResolution.UNASSIGNED
        elif f['self_assign']:
            assignee_id, resolution = ctx.requester_member_id, AssignmentResolution.EXPLICIT_RESOLVED
        elif f['assignee_text']:
            found = resolve_member(f['assignee_text'], members)
            if len(found) == 1:
                assignee_id, resolution = found[0].member_id, AssignmentResolution.EXPLICIT_RESOLVED
            elif len(found) > 1:
                opts = [ClarifyOption(m.member_id, m.display_name) for m in found]
                self._clarify(run, 'ASSIGNEE_AMBIGUOUS',
                              f'Có {len(found)} thành viên khớp "{f["assignee_text"]}". Bạn muốn giao cho ai?',
                              opts, text, ov, ['assignee'], WorkItemDraft(**draft_base), now)
                return
            else:
                if not members_page.complete:
                    raise _Stop(StopReason.READ_FAILED, 'Danh sách thành viên chưa đọc đủ — không thể xác định '
                                                        'người được giao. Thử lại sau.')
                opts = [ClarifyOption(m.member_id, m.display_name) for m in members if m.eligible] + \
                       [ClarifyOption(NONE_VALUE, 'Để trống (chưa giao)')]
                self._clarify(run, 'ASSIGNEE_NOT_FOUND',
                              f'Không tìm thấy thành viên "{f["assignee_text"]}" trong project. Chọn người khác hoặc '
                              'để trống?', opts, text, ov, ['assignee'], WorkItemDraft(**draft_base), now)
                return
        if f['compare'] and assignee_id:
            resolution = AssignmentResolution.EXPLICIT_COMPARED

        # ---- cycle (chỉ khi người dùng nói rõ)
        cycle_id: str | None = None
        if 'cycle_id' in ov:
            cycle_id = ov['cycle_id']
        elif f['cycle_text']:
            cycles = self._tool(run, 'list_cycles', lambda: self._r.list_cycles(pid), now,
                                why=f'Người dùng nêu Cycle "{f["cycle_text"]}" — tra ID Cycle').items
            x = f['cycle_text']
            hit = [c for c in cycles if fold(c.name) in (x, f'sprint {x}', f'cycle {x}')]
            if len(hit) == 1:
                cycle_id = hit[0].id
            else:
                opts = [ClarifyOption(c.id, c.name) for c in cycles] + [ClarifyOption(NONE_VALUE, 'Không gắn Cycle')]
                self._clarify(run, 'CYCLE_NOT_FOUND', f'Không tìm thấy Cycle "{x}". Bạn muốn gắn vào Cycle nào?',
                              opts, text, ov, ['cycle'], WorkItemDraft(**draft_base), now)
                return

        # ---- kiểm tra trùng (§7.1: cần read_complete trước khi kết luận không trùng)
        found = self._tool(run, 'search_work_items', lambda: self._r.search_work_items(pid, query=title), now,
                           why='Kiểm tra trùng trước khi lập đề xuất (§7.1, cần read_complete)')
        if not found.complete:
            raise _Stop(StopReason.READ_FAILED, 'Tìm Work Item chưa đọc đủ trang — không kết luận được là không '
                                                'trùng nên chưa lập đề xuất.')
        exact = [w for w in found.items if fold(w.title) == fold(title)]
        if exact and not ov.get('allow_duplicate'):
            ids = ', '.join(w.work_item_id for w in exact)
            self._clarify(run, 'DUPLICATE', f'Đã có Work Item cùng tiêu đề ({ids}). Vẫn tạo việc mới?',
                          [ClarifyOption('create', 'Vẫn tạo việc mới'), ClarifyOption('cancel', 'Hủy, không tạo')],
                          text, ov, [], WorkItemDraft(**draft_base), now)
            return
        dups = [DuplicateCandidate(work_item_id=w.work_item_id, title=w.title,
                                   match_basis='trùng tiêu đề' if w in exact else 'tiêu đề tương tự (từ khóa)',
                                   observed_at=found.fetched_at) for w in found.items]

        # ---- F03 khi chưa có assignee hoặc người dùng muốn so sánh
        action_id = f'act-{uuid.uuid4().hex[:12]}'
        draft = WorkItemDraft(**draft_base)
        rec: Recommendation | None = None
        if assignee_id is None or resolution == AssignmentResolution.EXPLICIT_COMPARED:
            rec = self._tool(run, 'recommend_assignees', lambda: self._f03.recommend(RecommendAssigneesInput(
                action_id=action_id, project_id=pid, work_item_draft=draft, explicit_assignee=assignee_id,
                request_id=f'req-{uuid.uuid4().hex[:10]}'), now=now), now,
                why=('Người dùng muốn so sánh với người đã chỉ định' if assignee_id
                     else 'Chưa có người được giao → gọi F03 lấy tối đa 3 gợi ý (§4.4)'))
            run.recommendation = rec
            run.events.append((EventType.F03_RECOMMENDATION, {
                'recommendation_id': rec.recommendation_id, 'eligible_count': len(rec.eligible_member_ids),
                'evaluated_count': len(rec.evaluated_member_ids),
                'candidate_ids': [c.member_id for c in rec.candidates], 'data_complete': rec.data_complete,
                'limitations': rec.limitations, 'model_version': rec.model_version,
                'requirements': rec.requirements,
                # Chỉ ID + nhãn + số đếm (không rationale/văn bản tự do) để Trace Viewer hiển thị evidence F03.
                'candidates': [{'rank': c.rank, 'member_id': c.member_id, 'fit_level': c.fit_level.value,
                                'evidence_work_item_ids': c.evidence_work_item_ids,
                                'skill_evidence_refs': c.skill_evidence_refs,
                                'open': c.workload_snapshot.open_count, 'overdue': c.workload_snapshot.overdue_count,
                                'gaps': len(c.gaps)} for c in rec.candidates]}))

        payload = CreateWorkItemPayload(
            title=title, description=f'Yêu cầu gốc (chat): {text.strip()[:500]}', priority=f['priority'],
            due_date=f['due_date'], assignee_ids=[assignee_id] if assignee_id else None, cycle_id=cycle_id)
        h = compute_payload_hash(action_id=action_id, project_id=pid, operation=Operation.CREATE_WORK_ITEM,
                                 revision=1, payload=payload)
        evidence = EvidenceRef(kind='OTHER', source_id=f'chat:{ctx.thread_id}:{ctx.message_id}', project_id=pid,
                               excerpt=text.strip()[:300], provenance='chat (dữ liệu người dùng, không tin cậy)',
                               captured_at=now)
        run.action = ProposedAction(
            action_id=action_id, project_id=pid, source_feature=SourceFeature.F05, operation=Operation.CREATE_WORK_ITEM,
            payload=payload, evidence_refs=[evidence], read_complete=found.complete, duplicate_candidates=dups,
            assignment_resolution=resolution, recommendation_id=rec.recommendation_id if rec else None,
            based_on_snapshot_at=found.fetched_at, revision=1, payload_hash=h, status=ActionStatus.DRAFT,
            created_at=now)
        run.f05 = F05Result(project_id=pid, natural_language_request=text, extracted_draft=draft,
                            duplicate_candidates=dups, read_complete=found.complete, proposed_action_id=action_id)

    # -------------------------------------------------------------- trả lời câu hỏi lại

    @staticmethod
    def interpret_answer(pending: PendingClarification, answer: str) -> dict[str, Any] | None:
        """Chuyển câu trả lời (value của nút hoặc chữ gõ) thành overrides. None = hủy; {} = chưa hiểu."""
        a = (answer or '').strip()
        if fold(a) in _CANCEL or a == 'cancel':
            return None
        ov = dict(pending.overrides)
        if pending.kind == 'MISSING_TITLE':
            if not a:
                return {}
            ov['title'] = a[:MAX_TITLE]
            return ov
        chosen = next((o for o in pending.options if o.value == a), None)
        if chosen is None:
            fa = fold(a)
            hits = [o for o in pending.options if fa and (fold(o.label) == fa or set(tokens(a)) <= set(tokens(o.label)))]
            chosen = hits[0] if len(hits) == 1 else None
        if chosen is None:
            return {}
        if pending.kind in ('ASSIGNEE_AMBIGUOUS', 'ASSIGNEE_NOT_FOUND'):
            ov['assignee_member_id'] = None if chosen.value == NONE_VALUE else chosen.value
        elif pending.kind == 'CYCLE_NOT_FOUND':
            ov['cycle_id'] = None if chosen.value == NONE_VALUE else chosen.value
        elif pending.kind == 'DUPLICATE':
            if chosen.value == 'cancel':
                return None
            ov['allow_duplicate'] = True
        return ov
