"""V3.2 §13.1 — Planning / Replanning chi phối vòng lặp Agent (bật bằng AgentLimits.planning_enabled).

Kế hoạch do LLM lập và sửa trong CÙNG lời gọi router (không thêm lượt gọi LLM). Backend thực thi các luật xác định:

- PLAN_REQUIRED: mọi bước có tác dụng (đọc, F03, F05, F02, đăng ký nguồn, lập đề xuất) cần kế hoạch đang hiệu lực.
  Hỏi lại / trả lời ngay được phép không có kế hoạch (yêu cầu đơn giản không bị ép thêm bước).
- PLAN_STEP: bước có tác dụng phải gắn `plan_step_id` của một bước TODO/DOING cùng loại; đi ngoài kế hoạch → phải
  lập lại kế hoạch (replan) có lý do.
- REPLAN_REQUIRED: khi quan sát bất thường (tool ERROR/INCOMPLETE, F03 lỗi) backend đặt cờ; bước kế tiếp phải gửi kế
  hoạch mới kèm `replan_reason`, nếu không bị từ chối — Agent không thể bỏ qua kết quả bất ngờ.
- DONE có kiểm chứng: chỉ đánh dấu DONE bước có tool khi bước đó đã thực sự được chạy trong run; bước không làm phải
  SKIPPED kèm lý do (replan). Kết thúc (trả lời / đề xuất) chỉ khi không còn bước công cụ TODO/DOING/BLOCKED.
- Giới hạn: tối đa MAX_REPLANS lần lập lại / run → LIMIT_REACHED('replan'), không vòng vô hạn.

Không đổi guardrails hiện có: luật kế hoạch chạy TRƯỚC check_decision và chỉ có thể từ chối thêm, không nới quy tắc.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from shared.models import StrictModel

if TYPE_CHECKING:
    from agent.routing import RouterDecision
    from agent.state import AgentGraphState

StepKind = Literal['READ', 'F03', 'F05', 'F02', 'ANALYZE', 'ASK', 'ANSWER', 'PROPOSE']
StepStatus = Literal['TODO', 'DOING', 'DONE', 'SKIPPED', 'BLOCKED']
MAX_PLAN_STEPS = 12
MAX_REPLANS = 4
TOOL_KINDS = frozenset({'READ', 'F03', 'F05', 'F02'})
_OPEN = frozenset({'TODO', 'DOING', 'BLOCKED'})


class PlanStep(StrictModel):
    step_id: str = Field(min_length=1, max_length=40)
    goal: str = Field(min_length=1, max_length=300)
    kind: StepKind
    status: StepStatus = 'TODO'


PLANNING_POLICY = (
    'Planning bật: với yêu cầu cần đọc dữ liệu/F03/F05/F02/đề xuất, gửi plan_json (array {step_id, goal, kind '
    'READ|F03|F05|F02|ANALYZE|ASK|ANSWER|PROPOSE, status}) và plan_step_id của bước đang làm. Chọn công cụ và thứ tự '
    'theo mục tiêu và quan sát — không có chuỗi bắt buộc. Kết quả bất ngờ (replan_required) → gửi plan_json mới kèm '
    'replan_reason. Chỉ đánh dấu DONE bước đã thực sự chạy; bước không cần nữa → SKIPPED kèm replan_reason. Hỏi lại '
    'hoặc trả lời ngay không cần plan.')


PLAN_REUSE_POLICY = (
    'Reuse the existing plan with plan_json="" when unchanged. '
    'Preserve step IDs, kinds, goals and order. '
    'Action-to-step mapping: CALL_READ_TOOL=READ, '
    'recommend_assignees=F03, RUN_F05_EXTRACTION=F05, '
    'RUN_F02_EXTRACTION and REGISTER_MEETING_SOURCE=F02, '
    'BUILD_PROPOSAL=PROPOSE. '
    'Every such action requires a matching TODO/DOING plan_step_id. '
    'ANSWER and ANALYZE cannot authorize BUILD_PROPOSAL. '
    'Include PROPOSE in the initial plan if a proposal is intended. '
    'If no matching step exists, revise the plan with replan_reason. '
    'Backend marks verified READ steps DONE. '
    'Never mark unverified tool steps DONE. '
    'Structural changes require replan_reason. '
    'Keep all business and evidence requirements.'
)

PLANNING_POLICY += ' ' + PLAN_REUSE_POLICY


def decision_step_kind(decision: 'RouterDecision') -> StepKind | None:
    """Loại bước kế hoạch tương ứng quyết định; None = quyết định không cần gắn bước (dừng do đọc lỗi)."""
    k = decision.kind
    if k == 'CALL_READ_TOOL':
        return 'F03' if decision.tool_name == 'recommend_assignees' else 'READ'
    return {'RUN_F05_EXTRACTION': 'F05', 'RUN_F02_EXTRACTION': 'F02', 'REGISTER_MEETING_SOURCE': 'F02',
            'ASK_CLARIFY': 'ASK', 'ANSWER_READ_ONLY': 'ANSWER', 'BUILD_PROPOSAL': 'PROPOSE'}.get(k)


def parse_plan(raw: str) -> list[PlanStep]:
    """plan_json (chuỗi) → list[PlanStep]; '' → []. Sai định dạng → ValueError (adapter đổi thành INVALID_OUTPUT)."""
    if not (raw or '').strip():
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f'plan_json không phải JSON: {exc.msg}') from exc
    if not isinstance(value, list):
        raise ValueError('plan_json phải là JSON array')
    steps = [PlanStep.model_validate(v) for v in value]
    if len(steps) > MAX_PLAN_STEPS:
        raise ValueError(f'plan_json tối đa {MAX_PLAN_STEPS} bước')
    if len({s.step_id for s in steps}) != len(steps):
        raise ValueError('plan_json có step_id trùng')
    return steps


def _structure(steps: list[PlanStep]) -> list[tuple[str, str, str]]:
    return [(s.step_id, s.kind, s.goal) for s in steps]


def check_plan(decision: 'RouterDecision',
               state: 'AgentGraphState') -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """(lý do từ chối | None, adopt, execute). Thuần, không I/O.

    adopt   = kế hoạch hợp lệ được ghi nhận (áp dụng kể cả khi bước bị từ chối vì chưa đủ điều kiện kế hoạch —
              LLM không phải gửi lại kế hoạch đúng).
    execute = bước đang chạy (DOING, attempted) — CHỈ áp dụng khi quyết định qua mọi guard và thực sự được chạy."""
    kind = decision_step_kind(decision)
    current = list(state.plan)
    proposed = list(decision.plan)
    replanned = bool(proposed) and bool(current) and _structure(proposed) != _structure(current)
    reason_given = bool(decision.replan_reason.strip())
    replanned = replanned or bool(
        current and proposed and state.replan_required and reason_given
    )
    attempted = set(state.attempted_plan_steps)

    # 1. Tính hợp lệ của BẢN kế hoạch gửi kèm (sai → không ghi nhận gì).
    if state.replan_required and not (proposed and reason_given) and kind not in ('ASK', None):
        return (f'REPLAN_REQUIRED: {state.replan_required}. Gửi plan_json mới kèm replan_reason (đổi công cụ/thứ tự, '
                'bỏ bước hoặc dừng có căn cứ) trước khi tiếp tục.'), {}, {}
    if replanned and not reason_given:
        return 'PLAN_CHANGED_WITHOUT_REASON: kế hoạch đổi bước/mục tiêu cần replan_reason.', {}, {}
    for s in proposed:
        if s.kind == 'PROPOSE' and s.status == 'DONE':
            return (
                f'PLAN_PROPOSE_NOT_EXECUTED: step {s.step_id} '
                'must remain TODO or DOING before BUILD_PROPOSAL. '
                'Reuse the existing plan with plan_json="" '
                'and the matching plan_step_id if unchanged.'
            ), {}, {}
        if (s.status == 'DONE' and s.kind in TOOL_KINDS
                and state.verified_plan_steps.get(s.step_id) != [s.kind, s.goal]):
            return (f'PLAN_DONE_UNVERIFIED: bước {s.step_id} chưa được chạy trong run này; chạy bước đó hoặc đánh '
                    'dấu SKIPPED kèm replan_reason.'), {}, {}
        if s.status == 'SKIPPED' and not reason_given and not any(
                c.step_id == s.step_id and c.status == 'SKIPPED' for c in current):
            return f'PLAN_SKIP_WITHOUT_REASON: bước {s.step_id} bị bỏ cần replan_reason.', {}, {}
    adopt: dict[str, Any] = {}
    if proposed:
        if replanned and state.replan_count + 1 > MAX_REPLANS:
            return 'REPLAN_LIMIT', {}, {}
        adopt['plan'] = proposed
        if replanned or not current:
            adopt['plan_version'] = state.plan_version + 1
        if replanned:
            adopt['replan_count'] = state.replan_count + 1
            adopt['replan_history'] = [*state.replan_history, decision.replan_reason.strip()[:300]][-MAX_REPLANS:]
        if state.replan_required and reason_given:
            adopt['replan_required'] = None
    effective = proposed or current

    # 2. Bước này có được kế hoạch cho phép không.
    if (kind in TOOL_KINDS or kind == 'PROPOSE') and not effective:
        return 'PLAN_REQUIRED: lập plan_json (các bước đọc/phân tích/đề xuất) trước bước có tác dụng.', adopt, {}
    if kind in TOOL_KINDS or kind == 'PROPOSE':
        step = next((s for s in effective if s.step_id == decision.plan_step_id), None)
        if step is None or step.status not in ('TODO', 'DOING') or step.kind != kind:
            return (f'PLAN_STEP_MISMATCH: bước {kind} cần plan_step_id của một bước {kind} đang TODO/DOING; đi ngoài '
                    'kế hoạch thì replan kèm replan_reason.'), adopt, {}
    if kind in ('ANSWER', 'PROPOSE') and effective:
        open_steps = [s.step_id for s in effective if s.kind in TOOL_KINDS and s.status in _OPEN]
        if open_steps:
            return (f'PLAN_INCOMPLETE: còn bước {", ".join(open_steps)} chưa xong; chạy tiếp hoặc replan (SKIPPED kèm '
                    'lý do) trước khi kết luận.'), adopt, {}

    execute: dict[str, Any] = {}
    if kind in TOOL_KINDS:
        execute['plan'] = [s.model_copy(update={'status': 'DOING'}) if s.step_id == decision.plan_step_id else s
                           for s in effective]
        execute['active_plan_step'] = decision.plan_step_id
        execute['verified_plan_steps'] = {
            key: value for key, value in state.verified_plan_steps.items()
            if key != decision.plan_step_id
        }
        execute['attempted_plan_steps'] = sorted(attempted | {decision.plan_step_id})
    return None, adopt, execute


def observe_for_replan(state: 'AgentGraphState') -> dict[str, Any]:
    """Quan sát MỚI kể từ lần route trước: ERROR/INCOMPLETE → bước đang làm BLOCKED + cờ replan_required.
    Gọi đầu reason_and_route (một chỗ, không đổi các node đọc)."""
    new = state.observations[state.plan_observations_seen:]
    if not new:
        return {}
    upd: dict[str, Any] = {'plan_observations_seen': len(state.observations)}
    calls = {c.call_id: c for c in state.tool_calls}

    def unexpected(o):
        if o.status == 'ERROR':
            return True

        call = calls.get(o.call_id)

        if o.status == 'INCOMPLETE':
            if call is not None and call.next_cursor:
                return False

            if o.tool_contract == 'recommend_assignees':
                return not any(
                    r.call_id == o.call_id
                    and r.kind == 'RECOMMENDATION'
                    for r in state.observed_records.values()
                )

            return True

        return o.status != 'SUCCESS' or not o.complete

    bad = [o for o in new if unexpected(o)]
    if bad and state.plan:
        o = bad[-1]
        code = o.safe_error_code.value if o.safe_error_code else o.status
        upd['replan_required'] = f'{o.tool_contract} trả {code} (call {o.call_id})'
        if state.active_plan_step:
            upd['plan'] = [s.model_copy(update={'status': 'BLOCKED'}) if s.step_id == state.active_plan_step else s
                           for s in state.plan]
    return upd


READ_ONLY_ALLOWED = frozenset({'CALL_READ_TOOL', 'ANSWER_READ_ONLY', 'STOP_READ_FAILED'})


def read_only_violation(decision: 'RouterDecision') -> str | None:
    """Entrypoint Agent nền (V3.2 §4): chỉ đọc + trả lời phân tích. Đề xuất ghi / hỏi người dùng / F02-F05 bị chặn
    tại guard (ngoài việc runtime nền không có F06/F07/F08)."""
    if decision.kind in READ_ONLY_ALLOWED:
        return None
    return (f'READ_ONLY_ENTRYPOINT: {decision.kind} không được phép trong phân tích nền; đọc thêm hoặc trả lời '
            'ANSWER_READ_ONLY (abstain nếu thiếu bằng chứng).')


def planning_view(state: 'AgentGraphState') -> dict[str, Any]:
    """Khối 'planning' trong ngữ cảnh router."""
    return {'policy': PLANNING_POLICY, 'plan': [s.model_dump() for s in state.plan],
            'plan_version': state.plan_version, 'replan_required': state.replan_required,
            'replans_used': state.replan_count, 'max_replans': MAX_REPLANS,
            'attempted_steps': list(state.attempted_plan_steps),
            'verified_steps': list(state.verified_plan_steps)}
