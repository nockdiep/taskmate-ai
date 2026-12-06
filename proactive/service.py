"""Proactive service (V3.2 §7 Proactive loop, §8 budget):

snapshot published → detector → upsert rủi ro → nhóm cảnh báo (P06) → job → Agent nền READ-only → validate evidence →
ghi kết quả của nhóm. Một nhóm = mọi rủi ro P01/P02/P07 của cùng Work Item (hoặc một rủi ro cấp dự án như P03) → MỘT
lượt phân tích tổng hợp; P03 và các nhóm khác được đưa vào làm ngữ cảnh liên quan (related_context).

- Agent nền = CÙNG lõi LangGraph (AgentRunner/graph) với AgentLimits(read_only=True): guard chặn BUILD_PROPOSAL/ASK/F02/
  F05; runtime nền không có F06/F07/F08 (fail closed). Thread riêng `proactive:<alert>:<fp>`, checkpointer bộ nhớ —
  không ghi vào checkpoint hội thoại của người dùng. session_user_id='system:proactive' (không giả danh MEMBER/OWNER).
- Detector KHÔNG chọn giải pháp: yêu cầu gửi Agent chỉ mô tả phát hiện + bằng chứng; Agent tự quyết đọc gì, có gọi F03
  (recommend_assignees) hay không (P02 không hardcode F03).
- Budget: 1 job đồng thời, ≤5 job/chu kỳ, ≤60s/job (ToolBudget Agent), ≤2 lần thử; chat được ưu tiên
  (interactive_busy → hoãn job chưa chạy). Hết budget/không có LLM → cảnh báo rule-based vẫn hiển thị, trạng thái
  phân tích SKIPPED/FAILED.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from proactive.dependencies import compare, compute, dependency_keys
from proactive.detectors import evaluate
from proactive.grounding import alert_rules, parse_analysis, render, verify
from proactive.store import JOB_LEASE_S, AlertStore

logger = logging.getLogger(__name__)

MAX_JOBS_PER_CYCLE = 5
AGENT_BUDGET_S = 60
SYSTEM_ACTOR = 'system:proactive'
_RULE_TEXT = {'P01': 'Work Item quá hạn hoặc sắp đến hạn (≤2 ngày)', 'P02': 'Work Item đang mở chưa có người phụ trách',
              'P03': 'chênh lệch số việc đang mở giữa các thành viên', 'P07': 'Work Item đang làm lâu không cập nhật'}


RELATED_MAX = 8                 # số cảnh báo liên quan tối đa đưa vào yêu cầu (giới hạn token)
_SEV = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}


def _claim_summary(analysis: Any) -> dict[str, Any] | None:
    """Tóm tắt kết luận ĐÃ KIỂM CHỨNG (READY) của một cảnh báo khác — không gồm văn bản LLM chưa kiểm chứng."""
    claim = analysis.get('claim') if isinstance(analysis, dict) else None
    if not isinstance(claim, dict) or not claim.get('conclusion'):
        return None
    out: dict[str, Any] = {'conclusion': claim['conclusion']}
    if claim.get('situation'):
        out['situation'] = str(claim['situation'])[:300]
    options = claim.get('options') or []
    chosen = claim.get('recommended_option')
    if isinstance(chosen, int) and 0 <= chosen < len(options):
        o = options[chosen]
        out['recommended'] = {'title': str(o.get('title'))[:160], 'member_ids': list(o.get('member_ids') or [])}
        if o.get('proposal'):
            out['recommended']['proposal'] = o['proposal']
    if claim.get('candidates'):
        out['f03_candidates'] = [c.get('member_id') for c in claim['candidates']]
    if claim.get('duplicate_of'):
        out['duplicate_of'] = claim['duplicate_of']
    return out


def _signals(a: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """[(rule, dữ kiện detector)] của một cảnh báo hoặc nhóm cảnh báo (nặng nhất trước)."""
    risks = a.get('risks') or []
    if risks:
        return [(r['rule'], (r.get('evidence') or {}).get('evidence') or {}) for r in risks]
    return [(a['rule'], (a.get('evidence') or {}).get('evidence') or {})]


def related_context(alert: dict[str, Any], open_alerts: list[dict[str, Any]],
                    items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """B2: các cảnh báo / nhóm cảnh báo KHÁC đang mở của cùng project (từ kho cảnh báo + snapshot đã đồng bộ; không gọi
    Plane/LLM) để Agent nền liên kết tín hiệu (cùng Cycle, cùng người phụ trách, quá tải — gồm P03 cấp dự án) và tránh
    khuyến nghị trùng/mâu thuẫn. Ưu tiên cùng Cycle hoặc cùng người với đối tượng, rồi theo mức độ. Chỉ kèm kết luận
    READY (đã kiểm chứng); kết quả STALE/FAILED không được đưa vào như căn cứ. Không quyết định thay Agent — chỉ là ngữ
    cảnh."""
    by_wi = {w.get('work_item_id'): w for w in items or []}

    def people_of(signals: list[tuple[str, dict[str, Any]]], f: dict[str, Any]) -> set[str]:
        return set(f.get('assignee_ids') or []) | {ev['max_member_id'] for _, ev in signals if ev.get('max_member_id')}

    def facts(a: dict[str, Any]) -> dict[str, Any]:
        w = by_wi.get(a['subject_id'])
        if w is None:
            return {}
        return {'cycle_id': w.get('cycle_id'), 'assignee_ids': list(w.get('assignee_ids') or []),
                'state_group': w.get('state_group'), 'due_date': w.get('due_date'), 'priority': w.get('priority')}

    own = facts(alert)
    own_cycle = own.get('cycle_id')
    own_people = people_of(_signals(alert), own)
    ranked = []
    for a in open_alerts:
        if a['alert_id'] == alert['alert_id'] or a['project_id'] != alert['project_id']:
            continue
        f = facts(a)
        signals = _signals(a)
        people = people_of(signals, f)
        link = []
        if own_cycle and f.get('cycle_id') == own_cycle:
            link.append('SAME_CYCLE')
        if own_people & people:
            link.append('SHARED_MEMBER')
        entry = {'rule': signals[0][0], 'subject_id': a['subject_id'], 'severity': a.get('severity'),
                 'title': str(a.get('title') or '')[:120], 'signal': signals[0][1], **f, 'link': link}
        if len(signals) > 1:                 # nhóm nhiều rủi ro: các tín hiệu còn lại của cùng đối tượng
            entry['other_risks'] = [{'rule': rule, 'signal': ev} for rule, ev in signals[1:]]
        if a.get('analysis_status') == 'READY':
            summary = _claim_summary(a.get('analysis'))
            if summary:
                entry['verified_analysis'] = summary
        else:
            entry['analysis_status'] = a.get('analysis_status')
        ranked.append(((0 if link else 1, _SEV.get(a.get('severity'), 3)), entry))
    ranked.sort(key=lambda x: x[0])
    return [e for _, e in ranked[:RELATED_MAX]]


def _related_text(alert: dict[str, Any]) -> str:
    related = alert.get('related') or []
    own = alert.get('subject_facts') or {}
    if not related:
        return ''
    import json as _json
    head = f" Đối tượng thuộc Cycle {own['cycle_id']}." if own.get('cycle_id') else ''
    return (f"{head} Các cảnh báo KHÁC đang mở trong cùng dự án (tín hiệu detector, dữ liệu snapshot; 'verified_analysis'"
            f" = kết luận đã kiểm chứng trước đó; 'link' = cùng Cycle / cùng người): "
            f"{_json.dumps(related, ensure_ascii=False, default=str)}. Hãy tự đánh giá các tín hiệu này có chung nguyên "
            'nhân hay ảnh hưởng chung tới tiến độ (cùng Cycle, cùng người phụ trách, quá tải) không; khuyến nghị cho cảnh '
            'báo này phải nhất quán với bức tranh chung, không trùng lặp hoặc mâu thuẫn với khuyến nghị đã kiểm chứng của '
            'cảnh báo khác (nếu khác thì giải thích vì sao). Khi cân nhắc người phụ trách, xét kỹ năng, khối lượng việc '
            'hiện tại, độ ưu tiên và bằng chứng; một người đang bị cảnh báo chênh lệch tải KHÔNG tự động bị loại — hãy '
            'đánh giá và nêu lý do. ID trong phần này chưa phải dữ liệu đã đọc trong lượt: muốn dùng làm bằng chứng thì '
            'phải đọc lại.')


def analysis_request(alert: dict[str, Any]) -> str:
    """Yêu cầu cho Agent nền: TÍN HIỆU của detector + định dạng kết quả. KHÔNG chỉ định công cụ, thứ tự đọc hay lời giải
    theo loại cảnh báo — Agent (cùng lõi LangGraph, READ-only) tự quyết đọc gì, đọc thêm khi thiếu/mâu thuẫn, tự đánh
    giá phương án. Backend chỉ kiểm chứng căn cứ của kết luận (proactive/grounding.py)."""
    risks = alert.get('risks') or []
    if len(risks) > 1:
        # Nhóm: nhiều tín hiệu của CÙNG đối tượng → một lượt phân tích tổng hợp (không chỉ định cách xử lý từng loại).
        signals = '; '.join(f"{r['rule']} – {_RULE_TEXT.get(r['rule'], r['rule'])}: "
                            f"{(r.get('evidence') or {}).get('evidence')}" for r in risks)
        head = (f"[Phân tích nền – nhóm cảnh báo {', '.join(r['rule'] for r in risks)}] Detector (quy tắc, không phải "
                f"kết luận) phát hiện {len(risks)} tín hiệu rủi ro trên CÙNG đối tượng {alert['subject_id']}: "
                f"{signals}. Hãy phân tích TỔNG HỢP các tín hiệu này (có thể chung nguyên nhân hoặc ảnh hưởng lẫn "
                'nhau) và đưa MỘT kết luận chung cho đối tượng; phương án cần xử lý các rủi ro còn đúng, không tách '
                'thành kết luận riêng cho từng tín hiệu. ')
    else:
        ev = alert.get('evidence') or {}
        head = (f"[Phân tích nền – cảnh báo {alert['rule']}] Detector (quy tắc, không phải kết luận) phát hiện tín "
                f"hiệu: {_RULE_TEXT.get(alert['rule'], alert['rule'])} (đối tượng {alert['subject_id']}). Dữ kiện "
                f"detector: {ev.get('evidence')}. ")
    return (head + 'Đây chỉ là tín hiệu; dữ liệu có thể đã đổi. Hãy tự xác định cần kiểm chứng và tìm hiểu '
            'thêm những gì để hiểu nguyên nhân thực tế, tự chọn dữ liệu và công cụ phù hợp, đọc thêm khi bằng chứng chưa đủ '
            'hoặc mâu thuẫn, điều chỉnh hướng phân tích theo kết quả đọc. Sau đó đánh giá các phương án xử lý khả thi cho '
            'tình huống CỤ THỂ này (so sánh lợi ích và rủi ro) và khuyến nghị một phương án. Không tạo đề xuất ghi, không '
            'giao việc; nêu người cụ thể chỉ khi có gợi ý nhân sự F03 đã nhận trong lượt này. Thiếu căn cứ thì nói rõ. '
            'Cuối câu trả lời đặt MỘT khối ```json``` gồm "conclusion" (một trong ACTION_PLAN, STAFFING_RECOMMENDATION, '
            'DUPLICATE_WORK, NO_ACTION_NEEDED, INSUFFICIENT_EVIDENCE, OTHER_RECOMMENDATION), "work_item_id" (Work Item '
            'liên quan, nếu có), "evidence_refs" (ID đã đọc trong lượt này). ACTION_PLAN thêm "situation" (nhận định ngắn '
            'về nguyên nhân), "options" (1–4 phương án, mỗi phương án {"title", "steps": [...], "benefits", "risks", '
            '"evidence_refs": [ID đã đọc hỗ trợ phương án], "member_ids": [chỉ ứng viên F03 đã nhận, có thể rỗng], '
            'tùy chọn "proposal": thay đổi cụ thể nếu phương án cần — {"operation": "ASSIGN", "work_item_id", '
            '"assignee_id" (ứng viên F03)} hoặc {"operation": "UPDATE_WORK_ITEM", "work_item_id", "due_date" '
            '(YYYY-MM-DD) và/hoặc "priority"}; người dùng sẽ duyệt trước khi thực hiện}) và '
            '"recommended_option" (chỉ số phương án khuyến nghị). STAFFING_RECOMMENDATION thêm "member_id" và '
            '"recommendation_id" của gợi ý F03 cho đúng Work Item; DUPLICATE_WORK thêm "duplicate_of". Backend đối chiếu '
            'mọi ID với dữ liệu đã đọc; căn cứ không kiểm chứng được sẽ bị loại; OTHER_RECOMMENDATION không được hiển thị.'
            + _related_text(alert))


def alert_action_request(alert: dict[str, Any], claim: dict[str, Any], option_index: int | None = None,
                         member_id: str | None = None) -> str:
    """Yêu cầu cho Agent tương tác khi người dùng bấm hành động trên cảnh báo: mang theo khuyến nghị ĐÃ KIỂM CHỨNG (và
    phương án được chọn) để người dùng không phải chat lại. Agent tự đọc lại dữ liệu hiện tại và tự quyết bước tiếp —
    không chỉ định công cụ, không có lời giải soạn sẵn theo loại cảnh báo; đề xuất (nếu có) vẫn qua F07 → F06."""
    facts = claim.get('facts') or {}
    what = '; '.join(f"{rule} ({_RULE_TEXT.get(rule, rule)})" for rule in alert_rules(alert))
    parts = [f"Thực hiện khuyến nghị đã kiểm chứng cho cảnh báo {what}"
             f": «{facts.get('title') or alert.get('title')}» (Work Item/đối tượng {alert['subject_id']}, cảnh báo {alert.get('alert_id') or alert['subject_id']})."]
    options = claim.get('options') or []
    chosen = claim.get('recommended_option') if option_index is None else option_index
    if isinstance(chosen, int) and 0 <= chosen < len(options):
        o = options[chosen]
        parts.append(f"Phương án đã chọn: {o.get('title')}. Các bước: {'; '.join(o.get('steps') or [])}. "
                     f"Lợi ích: {o.get('benefits') or '—'}. Rủi ro: {o.get('risks') or '—'}. "
                     f"Bằng chứng: {', '.join(o.get('evidence_refs') or [])}.")
    elif claim.get('conclusion') == 'STAFFING_RECOMMENDATION':
        names = ', '.join(f"{c.get('display_name')} ({c.get('member_id')})" for c in claim.get('candidates') or [])
        parts.append(f"Gợi ý F03 đã kiểm chứng ({claim.get('recommendation_id')}): {names}.")
    else:
        parts.append(f"Kết luận đã kiểm chứng: {claim.get('conclusion')}.")
    if member_id:
        cand = next((c for c in claim.get('candidates') or [] if c.get('member_id') == member_id), None)
        who = f"{cand.get('display_name')} ({member_id})" if cand else member_id
        parts.append(f"Người dùng chọn ứng viên F03: {who}.")
    parts.append('Hãy đọc lại dữ liệu hiện tại để xác minh khuyến nghị còn đúng (dữ liệu có thể đã đổi). Nếu còn đúng, '
                 'lập đề xuất cần thiết để thực hiện phương án qua quy trình đề xuất – phê duyệt hiện có; nếu không còn '
                 'đúng hoặc chưa đủ căn cứ, nói rõ lý do và điều cần làm thêm. Không tự ghi dữ liệu.')
    return ' '.join(parts)


_LLM_FAILURE_KEYS = ('provider_error', 'http_status', 'attempts', 'elapsed_ms')


def _llm_failure(state: Any) -> dict[str, Any] | None:
    """Phân loại AN TOÀN của LLM_UNAVAILABLE gần nhất (từ LLMUnavailableError.safe_details trong ContractError)."""
    if getattr(getattr(state, 'stop_reason', None), 'value', None) != 'LLM_UNAVAILABLE':
        return None
    for err in reversed(getattr(state, 'errors', None) or []):
        if getattr(getattr(err, 'code', None), 'value', None) == 'LLM_UNAVAILABLE':
            details = err.details or {}
            out = {k: details[k] for k in _LLM_FAILURE_KEYS if k in details}
            return out or {'provider_error': 'UNKNOWN'}
    return {'provider_error': 'UNKNOWN'}


def _retryable(result: dict[str, Any]) -> bool:
    reason = result.get('stop_reason')
    if reason == 'LLM_UNAVAILABLE':
        return (result.get('llm_failure') or {}).get('provider_error') not in {
            'AUTH', 'BAD_REQUEST', 'NOT_CONFIGURED', 'REFUSAL'}
    return reason in {'READ_FAILED', 'TIMEOUT', 'UPSTREAM_ERROR'}


class AgentAnalyzer:
    """Chạy một lượt Agent READ-only cho một alert. runner_factory() → AgentRunner nền (dựng sẵn, dùng lại)."""

    def __init__(self, runner_factory: Callable[[], Any], *, trace: Any = None):
        self._factory = runner_factory
        self._runner = None
        self._lock = threading.Lock()
        self._trace = trace            # WI-04: runtime.proactive_trace.ProactiveTrace (None = không ghi)

    def __call__(self, alert: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._runner is None:
                self._runner = self._factory()
        thread = f"proactive:{alert['alert_id']}:{alert['fingerprint']}:{alert.get('analysis_generation') or ''}"
        request = analysis_request(alert)
        resume = getattr(self._runner, 'resume_background', None)
        resumed = resume(thread, request, alert['project_id']) if resume and alert.get('resume_deferred') else None
        if resumed is None:
            state = self._runner.start_turn(thread_id=thread, session_user_id=SYSTEM_ACTOR, user_request=request,
                                            project_id=alert['project_id'])
            offset = 0
        else:
            state, offset = resumed
        started = time.monotonic()
        result = self._result(alert, state)
        if self._trace is not None:
            self._trace.analysis(alert, state, result, duration_ms=int((time.monotonic() - started) * 1000))
        from shared.llm_cost import summarize_run
        usage = summarize_run([(e.event_type.value, e.payload) for e in getattr(state, 'trace_outbox', ())[offset:]
                               if e.run_id == state.run_id])
        result['usage'] = {**usage, 'trace_id': state.trace_id}
        return result

    def _result(self, alert: dict[str, Any], state: Any) -> dict[str, Any]:
        result = self._result_core(alert, state)
        # Chẩn đoán (an toàn: mã/loại, không nội dung): vì sao Agent core thay câu trả lời (answer_limitations) và vì
        # sao LLM không khả dụng (category / HTTP status / số lần thử / thời gian) — lưu cùng kết quả / lỗi của job.
        limits = [dict(x) for x in (getattr(state, 'answer_limitations', None) or []) if isinstance(x, dict)]
        if limits:
            result['answer_limitations'] = limits
        failure = _llm_failure(state)
        if failure:
            result['llm_failure'] = failure
        return result

    def _result_core(self, alert: dict[str, Any], state: Any) -> dict[str, Any]:
        tools = [o.tool_contract for o in state.observations]
        stop = state.stop_reason.value if state.stop_reason else None
        if getattr(state, 'limit_kind', None) == 'interactive_priority':
            return {'status': 'DEFERRED', 'stop_reason': 'INTERACTIVE_PRIORITY', 'trace_id': state.trace_id}
        if stop != 'ANSWER_READ_ONLY' or not (state.answer_text or '').strip():
            return {'status': 'FAILED', 'stop_reason': stop, 'tools': tools, 'trace_id': state.trace_id}
        # WI-03.1: kết luận có cấu trúc, backend kiểm chứng quan hệ claim ↔ dữ liệu đã đọc (proactive/grounding.py).
        # Văn bản LLM KHÔNG hiển thị: answer READY dựng từ claim đã xác minh (render).
        basis = state.answer_basis
        backend_staffing = False
        if basis == 'VERIFIED_OVERDUE_ITEM' and 'P01' in alert_rules(alert):
            claim = {'conclusion': 'REVIEW_DEADLINE', 'work_item_id': alert['subject_id'],
                     'evidence_refs': [alert['subject_id']]}
        elif basis == 'BACKEND_UNVERIFIED_READ':
            # Agent core đã thay văn bản LLM vì còn lần đọc chưa xác minh → abstain do backend xác định.
            claim = {'conclusion': 'INSUFFICIENT_EVIDENCE'}
        elif basis == 'F03_VERIFIED_RECOMMENDATION' and state.answer_recommendation_id:
            # Agent core đã thay văn bản LLM bằng tóm tắt F03 → claim dựng từ state (không chọn một người).
            claim = {'conclusion': 'STAFFING_RECOMMENDATION', 'recommendation_id': state.answer_recommendation_id}
            backend_staffing = True
        else:
            claim = parse_analysis(state.answer_text)
        base = {'tools': tools, 'f03_called': 'recommend_assignees' in tools, 'trace_id': state.trace_id,
                'answer_basis': basis}
        if claim is None:
            return {**base, 'status': 'FAILED', 'stop_reason': 'UNSTRUCTURED_ANALYSIS'}
        verified_claim, refs, errors = verify(alert, state, claim, backend_staffing=backend_staffing)
        if verified_claim is None:
            return {**base, 'status': 'FAILED', 'stop_reason': 'UNGROUNDED_CLAIM', 'grounding_errors': errors,
                    'conclusion': claim.get('conclusion')}
        if basis == 'BACKEND_UNVERIFIED_READ':
            verified_claim['reason'] = 'BACKEND_UNVERIFIED_READ'
        return {**base, 'status': 'READY', 'answer': render(verified_claim)[:4000],
                'conclusion': verified_claim['conclusion'],
                'claim': verified_claim, 'evidence_refs': refs, 'stop_reason': stop,
                'plan_version': state.plan_version, 'replans': state.replan_count}


class ProactiveService:
    def __init__(self, alerts: AlertStore, sync_store: Any, *, workspace: str,
                 analyzer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 now: Callable[[], datetime] | None = None, interactive_busy: Callable[[], bool] | None = None,
                 max_jobs_per_cycle: int = MAX_JOBS_PER_CYCLE, trace: Any = None, lease_s: float = JOB_LEASE_S):
        self.alerts = alerts
        self.sync_store = sync_store
        self.workspace = workspace
        self.analyzer = analyzer
        self.trace = trace             # WI-04: audit P06 / job nền (None = không ghi)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.interactive_busy = interactive_busy or (lambda: False)
        self.lease_s = lease_s
        self.max_jobs = max_jobs_per_cycle
        self.metrics: dict[str, Any] = {'detect_runs': 0, 'jobs_done': 0, 'jobs_failed': 0, 'deferred_busy': 0}

    def on_snapshot_published(self, project_id: str, generation_id: str) -> dict[str, int]:
        """Gọi từ SyncService.on_published: generation đã publish = đọc ĐẦY ĐỦ → được phép resolve."""
        items, info = self.sync_store.entities(self.workspace, project_id, 'WORK_ITEM', generation_id)
        members, _ = self.sync_store.entities(self.workspace, project_id, 'MEMBER', generation_id)
        if info is None:
            return {}
        findings, unknown = evaluate(items, members, now=self.now())
        self.metrics['detect_runs'] += 1
        stats = self.alerts.upsert_findings(self.workspace, project_id, generation_id, findings, self.now(),
                                            unknown=unknown)
        stats.update(self.check_dependencies(project_id, items, members))
        return stats

    # ------------------------------------------------------------------ WI-03.2 Adaptive P06 (dependency)

    def _snapshot(self, project_id: str, generation_id: str | None = None):
        """(generation_id, items, members) của snapshot đã publish; None nếu không có/đã bị dọn."""
        if self.sync_store is None:
            return None
        items, info = self.sync_store.entities(self.workspace, project_id, 'WORK_ITEM', generation_id)
        members, minfo = self.sync_store.entities(self.workspace, project_id, 'MEMBER', generation_id)
        if info is None or minfo is None:
            return None
        return info['generation_id'], items, members

    def check_dependencies(self, project_id: str, items: list[dict] | None = None,
                           members: list[dict] | None = None) -> dict[str, int]:
        """So dependency của các phân tích đang theo dõi với snapshot hiện hành: đổi → STALE + phân tích lại
        (cooldown); thiếu dữ liệu → STALE (không còn đáng tin), không enqueue; y hệt → giữ nguyên."""
        counts = {'dependency_changed': 0, 'dependency_unknown': 0}
        if items is None or members is None:
            snap = self._snapshot(project_id)
            if snap is None:
                return counts
            _, items, members = snap
        for watched in self.alerts.dependency_watch(self.workspace, project_id):
            new = compute(watched['digests'], items, members)
            outcome = compare(watched['digests'], new)
            if self.alerts.apply_dependency_check(watched, outcome, self.now()):
                if outcome != 'SAME':
                    counts[f'dependency_{outcome.lower()}'] += 1
                if self.trace is not None:      # chỉ khi trạng thái thực sự đổi (SAME chỉ ghi khi khôi phục READY)
                    self.trace.dependency(watched['alert_id'], outcome, old=watched['digests'], new=new)
        return counts

    def _basis(self, project_id: str, gen0: str | None, result: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """(dependencies để lưu, căn cứ đã đổi trong lúc Agent chạy?). Không có sync store → (None, False)."""
        claim = result.get('claim') or {}
        keys = dependency_keys(claim)
        now_snap = self._snapshot(project_id)
        if not keys or now_snap is None:
            return None, False
        gen_now, items, members = now_snap
        digests = compute(keys, items, members)
        if gen0 is not None and gen0 != gen_now:
            then = self._snapshot(project_id, gen0)
            if then is None or compute(keys, then[1], then[2]) != digests:
                return None, True        # snapshot lúc claim đã bị dọn hoặc căn cứ đổi → không tin kết quả này
        return {'digests': digests, 'generation_id': gen_now}, False

    def _with_related(self, alert: dict[str, Any], items: list[dict[str, Any]] | None) -> dict[str, Any]:
        """B2: alert + ngữ cảnh tổng hợp (cảnh báo khác cùng project, dữ kiện snapshot của đối tượng). Chỉ đọc SQLite
        cục bộ; lỗi đọc → phân tích riêng lẻ như trước (không chặn job)."""
        try:
            others = self.alerts.list_groups(self.workspace, [alert['project_id']], SYSTEM_ACTOR, visibility='ALL')
            related = related_context(alert, others, items)
        except Exception:  # noqa: BLE001 — ngữ cảnh phụ, không làm hỏng job
            logger.warning('proactive related context unavailable', exc_info=False)
            return alert
        w = next((x for x in items or [] if x.get('work_item_id') == alert['subject_id']), None)
        own = {'cycle_id': w.get('cycle_id')} if w else {}
        return {**alert, 'related': related, 'subject_facts': own}

    def run_jobs(self) -> list[dict[str, Any]]:
        done: list[dict[str, Any]] = []
        for _ in range(self.max_jobs):
            if self.interactive_busy():
                self.metrics['deferred_busy'] += 1
                break
            job = self.alerts.claim_job(self.now(), lease_s=self.lease_s)
            if job is None:
                break
            alert = self.alerts.get_group(job['alert_id'])      # nhóm cảnh báo: mọi rủi ro của cùng đối tượng
            if alert is None or alert['fingerprint'] != job['fingerprint']:
                self.alerts.record_cost(job, 'SKIPPED', {'cost_complete': True, 'est_cost_total_usd': 0}, self.now())
                self.alerts.complete_job(job, {'status': 'SKIPPED'}, self.now())
                continue
            if self.analyzer is None:            # không có LLM nền: chỉ tín hiệu detector, không gọi là Agent
                self.alerts.record_cost(job, 'SKIPPED', {'cost_complete': True, 'est_cost_total_usd': 0}, self.now())
                self.alerts.complete_job(job, {'status': 'SKIPPED', 'reason': 'BACKGROUND_AGENT_DISABLED'}, self.now())
                continue
            snap0 = self._snapshot(alert['project_id'])
            gen0 = snap0[0] if snap0 else None
            alert = self._with_related(alert, snap0[1] if snap0 else None)
            alert = {**alert, 'analysis_generation': gen0, 'resume_deferred': job.get('safe_error_code') == 'INTERACTIVE_PRIORITY'}
            started = time.monotonic()

            def record(outcome, usage):
                self.alerts.record_cost(job, outcome, {**(usage or {}),
                                        'wall_ms': round((time.monotonic() - started) * 1000)}, self.now())

            try:
                result = self.analyzer(alert)
            except Exception as exc:  # noqa: BLE001
                logger.warning('proactive job error alert=%s rule=%s exc=%s', alert['alert_id'][:12], alert['rule'],
                               type(exc).__name__)
                state = self.alerts.fail_job(job, type(exc).__name__.upper()[:40], self.now(),
                                             detail={'exception': type(exc).__name__})
                record(state, None)
                self.metrics['jobs_failed'] += 1
                done.append({'alert_id': alert['alert_id'], 'state': state})
                continue
            usage = result.pop('usage', None)
            if result.get('status') == 'DEFERRED':
                record('DEFERRED', usage)
                self.alerts.defer_for_interaction(job, self.now())
                self.metrics['deferred_busy'] += 1
                break
            if result.get('status') != 'READY':
                detail = {k: result[k] for k in ('stop_reason', 'llm_failure', 'answer_limitations',
                                                 'grounding_errors', 'conclusion', 'trace_id') if result.get(k)}
                logger.warning('proactive job failed alert=%s rule=%s %s', alert['alert_id'][:12], alert['rule'],
                               ' '.join(f'{k}={v}' for k, v in detail.items()))
                state = self.alerts.fail_job(job, str(result.get('stop_reason') or 'NO_ANSWER'), self.now(),
                                             detail=detail, retry=_retryable(result))
                record(state, usage)
                self.metrics['jobs_failed'] += 1
                done.append({'alert_id': alert['alert_id'], 'state': state})
                if result.get('stop_reason') == 'LLM_UNAVAILABLE':
                    break
                continue
            deps, changed = self._basis(alert['project_id'], gen0, result)
            if changed:                           # dependency đổi trong lúc Agent chạy → không ghi, phân tích lại
                requeued = self.alerts.requeue_job(job, self.now())
                record('REQUEUED' if requeued else 'SUPERSEDED', usage)
                done.append({'alert_id': alert['alert_id'], 'state': 'REQUEUED' if requeued else 'SUPERSEDED'})
                if self.trace is not None:
                    self.trace.job(alert['alert_id'], 'REQUEUED:BASIS_CHANGED_DURING_RUN' if requeued
                                   else 'SUPERSEDED:BASIS_CHANGED_DURING_RUN')
                continue
            # Rủi ro (rule → fingerprint) mà lượt phân tích này đã bao quát — để hiển thị / đối chiếu theo từng rủi ro.
            result['risks'] = {r['rule']: r['fingerprint'] for r in alert.get('risks') or []}
            if result.get('answer_limitations'):
                logger.info('proactive analysis limited alert=%s rule=%s conclusion=%s limitations=%s',
                            alert['alert_id'][:12], alert['rule'], result.get('conclusion'),
                            result['answer_limitations'])
            ok = self.alerts.complete_job(job, result, self.now(), dependencies=deps)
            record('SUCCEEDED' if ok else 'SUPERSEDED', usage)
            self.metrics['jobs_done'] += ok
            done.append({'alert_id': alert['alert_id'], 'state': 'SUCCEEDED' if ok else 'SUPERSEDED'})
            if ok and deps is not None:
                # Snapshot mới publish xen giữa lúc tính dependency và lúc ghi → kiểm lại ngay (không chờ lần sau).
                snap = self._snapshot(alert['project_id'])
                if snap is not None and snap[0] != deps['generation_id']:
                    self.check_dependencies(alert['project_id'], snap[1], snap[2])
        return done


class ProactiveWorker:
    def __init__(self, service: ProactiveService, *, tick_s: float = 20.0):
        self.service = service
        self.tick_s = tick_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name='taskmate-proactive', daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.service.run_jobs()
            except Exception:  # noqa: BLE001
                logger.exception('proactive cycle failed')
            self._stop.wait(self.tick_s)

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                return False
        return True
