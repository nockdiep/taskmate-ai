"""Schema structured output gửi lên Claude API ("wire schema") — CHỈ dùng ở tầng adapter (agent/llm_anthropic.py).

Vì sao có lớp này (bằng chứng đo thật 2026-11-23, xem báo cáo chẩn đoán):
- Cùng request router: có output_format=RouterDecision → không nhận được HTTP header sau 60s (2 lần đo + 3 run UI);
  bỏ output_format → header 1.17s, xong 3.66s. Model/key/mạng/prompt không phải nguyên nhân.
- Docs Structured outputs: schema được compile thành grammar; mỗi tham số optional "roughly doubles a portion of the
  grammar's state space", tham số union (anyOf / nullable) "exponential compilation cost", object lồng có optional
  "compound the complexity"; compile timeout phía API tới 180s (> 60s ngân sách Agent §3.2).
- RouterDecision (theo schema SDK gửi): 17 optional + 11 union + object proposal lồng optional; F05Extraction: 15 + 8.

Nguyên tắc (không đổi contract nội bộ):
- Wire model: MỌI trường required, KHÔNG union/nullable, không object lồng có trường optional → 0 optional, 0 union.
- Vắng mặt được mã hóa tất định: chuỗi rỗng "" / danh sách rỗng. Object lồng phức tạp (proposal) → chuỗi JSON, như
  tiền lệ tool_args_json đã có trong RouterDecision.
- Giải mã → dict → RouterDecision / F05Extraction.model_validate (StrictModel extra=forbid + validator theo kind). Lỗi
  giải mã hay validate → ValueError để adapter đổi thành LLMInvalidOutputError (graph đếm INVALID_OUTPUT như cũ).
- Không điền giá trị thay LLM ngoài phép mã hóa ""/[] ↔ None; trường do code điền (F05 dropped_fields) không có trên wire.
F02ExtractionLLM (4 optional, 3 union) KHÔNG đổi: chưa có bằng chứng lỗi, độ phức tạp thấp.
"""
from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent.f05 import F05Extraction, FieldEvidence
from agent.planning import parse_plan
from agent.routing import DecisionKind, ProposalSpec, RouterDecision
from shared.models import Intent, Priority

WIRE_SCHEMA_VERSION = 'wire-v1'

_EMPTY = 'Chuỗi rỗng "" nghĩa là không có (null).'
IntentOrEmpty = Literal.__getitem__(('', *(i.value for i in Intent)))  # enum chuỗi + "" (không phải union)
PriorityOrEmpty = Literal.__getitem__(('', *(p.value for p in Priority)))


class _Wire(BaseModel):
    model_config = ConfigDict(extra='forbid')


def _proposal_schema_doc() -> str:
    """JSON schema gọn của ProposalSpec (kiểu + enum) cho mô tả proposal_json. Mô tả không thuộc cấu trúc grammar nên
    không tăng chi phí compile; thiếu nó, model chỉ biết tên khóa (live WI-23: BUILD_PROPOSAL F05 INVALID_OUTPUT ×2)."""
    schema = ProposalSpec.model_json_schema()
    schema.pop('description', None)
    schema.pop('title', None)

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in ('title', 'default')}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node
    return json.dumps(strip(schema), ensure_ascii=False, separators=(',', ':'))


class RouterDecisionWire(_Wire):
    kind: DecisionKind
    decision_summary: str = Field(description='Một câu ngắn nêu lý do chọn bước (1–500 ký tự).')
    intent: IntentOrEmpty = Field(description=_EMPTY)
    project_id: str = Field(description=_EMPTY)
    tool_name: str = Field(description='Tên read tool khi kind=CALL_READ_TOOL. ' + _EMPTY)
    tool_args_json: str = Field(description=(
        'JSON object (dạng chuỗi) tham số của tool; "{}" nếu không có. Với F02 clarification, dùng khóa '
        '"f02_assignee_selections" là array object extract_id/member_id/evidence_quote.'))
    clarification_question: str = Field(description='Câu hỏi khi kind=ASK_CLARIFY. ' + _EMPTY)
    missing_fields: list[str]
    answer_text: str = Field(description='Câu trả lời khi kind=ANSWER_READ_ONLY. ' + _EMPTY)
    asserts_absence: bool
    proposal_json: str = Field(description=(
        'Khi kind=BUILD_PROPOSAL: phần "proposal" dưới dạng CHUỖI JSON object theo đúng schema sau (không thêm khóa '
        'khác; khóa không dùng thì bỏ qua): ' + _proposal_schema_doc() + '. F05/F02: KHÔNG đưa title/description/'
        'priority/due_date ở cấp proposal — backend lấy từ kết quả F05/F02 đã kiểm tra. F01 (intent GOAL_TO_WORK): mỗi '
        'phần tử f01_items có coverage CREATE BẮT BUỘC có "title" (và có thể có "description", "recommendation_id") '
        'ngay trong phần tử đó; MỌI phần tử f01_items BẮT BUỘC có "scope_quote" (nguyên văn trong hội thoại) và '
        '"scope_basis" (STATED|INFERRED). Chỉ CHAT_TO_WORK được thay đổi Work Item ĐÃ CÓ bằng "work_item_changes" (due_date/priority/'
        'assignee nằm trong từng phần tử). Ý nghĩa các khóa như quy tắc trong system prompt. Các kind khác: "".'))
    working_notes: str = Field(description=(
        'Ghi chú làm việc ngắn (≤2000 ký tự) để dùng lại ở lượt sau: các phần của mục tiêu, hạng mục đang xét với '
        'title chính xác, việc đã xong/còn lại, vấn đề cần xử lý. Cập nhật từ working_notes_from_previous_step. '
        + _EMPTY))


class RouterDecisionPlanningWire(RouterDecisionWire):
    """V3.2 planning bật: thêm 3 trường bắt buộc (vẫn 0 optional/0 union). Planning tắt → dùng RouterDecisionWire V2."""
    plan_json: str = Field(description=(
        'Chỉ khi ngữ cảnh có khối "planning": kế hoạch dạng CHUỖI JSON array [{step_id, goal, kind '
        '(READ|F03|F05|F02|ANALYZE|ASK|ANSWER|PROPOSE), status (TODO|DOING|DONE|SKIPPED|BLOCKED)}]; gửi khi lập mới, '
        'cập nhật trạng thái hoặc lập lại. ' + _EMPTY))
    plan_step_id: str = Field(description=(
        'Exact ID of a matching TODO/DOING step in the effective plan. '
        'BUILD_PROPOSAL requires PROPOSE, not ANSWER or ANALYZE. '
        'If absent, submit a revised plan and replan_reason. '
        'Reuse the existing step ID when plan_json is empty. ' + _EMPTY))
    replan_reason: str = Field(description='Lý do đổi kế hoạch (bắt buộc khi replan_required hoặc đổi/bỏ bước). '
                                           + _EMPTY)


class F05ExtractionWire(_Wire):
    title: str = Field(description=_EMPTY)
    description: str = Field(description=_EMPTY)
    acceptance_criteria: list[str] = Field(description='[] nghĩa là không có.')
    priority: PriorityOrEmpty = Field(description=_EMPTY)
    due_date: str = Field(description='Ngày dạng YYYY-MM-DD. ' + _EMPTY)
    required_skills: list[str]
    project_text: str = Field(description=_EMPTY)
    assignee_text: str = Field(description=_EMPTY)
    cycle_text: str = Field(description=_EMPTY)
    label_texts: list[str]
    assignee_directive: Literal['NONE', 'LEAVE_UNASSIGNED']
    field_evidence: list[FieldEvidence]
    missing_fields: list[str]
    ambiguities: list[str]


def _none_if_empty(value: str) -> str | None:
    return value if value.strip() else None


def router_from_wire(w: RouterDecisionWire) -> RouterDecision:
    proposal: Any = None
    if w.proposal_json.strip():
        try:
            proposal = json.loads(w.proposal_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f'proposal_json không phải JSON: {exc.msg}') from exc
        if not isinstance(proposal, dict):
            raise ValueError('proposal_json phải là JSON object')
    try:
        wire_args = json.loads(w.tool_args_json or '{}')
    except json.JSONDecodeError as exc:
        raise ValueError(f'tool_args_json không phải JSON: {exc.msg}') from exc
    if not isinstance(wire_args, dict):
        raise ValueError('tool_args_json phải là JSON object')
    selections = wire_args.pop('f02_assignee_selections', [])
    if not isinstance(selections, list):
        raise ValueError('tool_args_json.f02_assignee_selections phải là JSON array')
    return RouterDecision.model_validate({
        'kind': w.kind,
        'decision_summary': w.decision_summary,
        'intent': w.intent or None,
        'project_id': _none_if_empty(w.project_id),
        'tool_name': _none_if_empty(w.tool_name),
        'tool_args_json': json.dumps(wire_args, ensure_ascii=False, separators=(',', ':')),
        'clarification_question': _none_if_empty(w.clarification_question),
        'missing_fields': list(w.missing_fields),
        'answer_text': _none_if_empty(w.answer_text),
        'asserts_absence': w.asserts_absence,
        'proposal': proposal,
        'f02_assignee_selections': selections,
        'working_notes': w.working_notes.strip()[:2000],
        'plan': [s.model_dump() for s in parse_plan(getattr(w, 'plan_json', ''))],
        'plan_step_id': _none_if_empty(getattr(w, 'plan_step_id', '')),
        'replan_reason': getattr(w, 'replan_reason', '').strip()[:300],
    })


class RouterDecisionPlanned(RouterDecision):
    """Khóa chọn wire của router khi planning bật (adapter: output_model). Giải mã vẫn ra RouterDecision."""


def router_output_model(context: Any) -> type[BaseModel]:
    """RouterDecisionPlanned nếu ngữ cảnh có khối planning, ngược lại RouterDecision (schema V2 không đổi)."""
    return RouterDecisionPlanned if getattr(context, 'planning', None) is not None else RouterDecision


def f05_from_wire(w: F05ExtractionWire) -> F05Extraction:
    return F05Extraction.model_validate({
        'title': _none_if_empty(w.title),
        'description': _none_if_empty(w.description),
        'acceptance_criteria': list(w.acceptance_criteria) or None,
        'priority': w.priority or None,
        'due_date': _none_if_empty(w.due_date),
        'required_skills': list(w.required_skills),
        'project_text': _none_if_empty(w.project_text),
        'assignee_text': _none_if_empty(w.assignee_text),
        'cycle_text': _none_if_empty(w.cycle_text),
        'label_texts': list(w.label_texts),
        'assignee_directive': w.assignee_directive,
        'field_evidence': [e.model_dump() for e in w.field_evidence],
        'missing_fields': list(w.missing_fields),
        'ambiguities': list(w.ambiguities),
    })


# output model nội bộ → (wire model gửi API, hàm giải mã về contract nội bộ)
WIRE_FORMATS: dict[type[BaseModel], tuple[type[BaseModel], Any]] = {
    RouterDecision: (RouterDecisionWire, router_from_wire),
    RouterDecisionPlanned: (RouterDecisionPlanningWire, router_from_wire),
    F05Extraction: (F05ExtractionWire, f05_from_wire),
}
