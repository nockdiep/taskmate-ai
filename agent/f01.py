"""F01 Goal-to-Work (SPEC v7.2 §4.1, P1 basic) — năng lực của Agent trung tâm, KHÔNG phải workflow riêng.

LLM (router) tự đọc Work Item và đối chiếu coverage, rồi chọn BUILD_PROPOSAL intent=GOAL_TO_WORK với
proposal.f01_items; guard (agent.routing._check_f01_proposal) chỉ phủ quyết. Module này dựng kết quả từ quyết định đã
được guard chấp nhận, dùng shared contract sẵn có (F01Result, GoalCoverageItem, EvidenceRef GOAL_REFERENCE):
- mỗi hạng mục CREATE → một ProposedAction CREATE_WORK_ITEM (title/description do LLM đề xuất ở cấp nhóm); evidence
  GOAL_REFERENCE (phần mục tiêu) + PLANE_WORK_ITEM cho Work Item liên quan (F07 kiểm ID có thật);
- các mục CREATE thành một ProposalBatch (§4.5) qua F07 → F06 như F02/F05;
- không có CREATE → kết quả đối chiếu trả lời như read-only (không HITL).
F01 không gán assignee/priority/deadline/Cycle. LLM có thể tự gọi recommend_assignees cho TỪNG hạng mục CREATE (§4.5,
title/description của hạng mục) rồi ghi recommendation_id → action RECOMMENDED (người dùng chọn ở F06); không gọi /
F03 lỗi → UNASSIGNED. Không có chuỗi F01 → F03 cố định: guard chỉ đối chiếu recommendation_id với đúng hạng mục.
"""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from shared.hashing import compute_source_hash
from shared.models import EvidenceRef, F01Result, GoalCoverageItem

if TYPE_CHECKING:
    from agent.routing import F01GoalItem

F01_PROVENANCE = 'F01:goal_text (yêu cầu người dùng trong phiên)'
_COVERAGE_TEXT = {'KEEP': 'Đã có', 'PARTIAL': 'Có một phần', 'CREATE': 'Đề xuất tạo mới', 'CLARIFY': 'Cần làm rõ'}


def goal_ref(goal_text: str) -> str:
    """ID ổn định của mục tiêu (theo nội dung) — dùng làm source_ref của lô và source_id của GOAL_REFERENCE."""
    return f'goal-{compute_source_hash(goal_text)[:16]}'


def goal_evidence(item: 'F01GoalItem', *, ref: str, project_id: str, now: datetime) -> list[EvidenceRef]:
    refs = [EvidenceRef(kind='GOAL_REFERENCE', source_id=ref, project_id=project_id, excerpt=item.goal_part[:500],
                        provenance=F01_PROVENANCE, captured_at=now)]
    refs += [EvidenceRef(kind='PLANE_WORK_ITEM', source_id=wid, project_id=project_id,
                         provenance='Plane READ (search_work_items đã đọc)', captured_at=now)
             for wid in item.work_item_refs]
    return refs


def build_f01_result(items: 'list[F01GoalItem]', *, goal_text: str, project_id: str, read_complete: bool,
                     action_ids: dict[int, str], now: datetime) -> F01Result:
    """action_ids: chỉ số hạng mục CREATE → action_id đã dựng."""
    ref = goal_ref(goal_text)
    coverage = [GoalCoverageItem(goal_ref=f'{ref}#{i + 1}', goal_text=it.goal_part, coverage=it.coverage,
                                 work_item_refs=list(it.work_item_refs), rationale=it.rationale,
                                 evidence_refs=goal_evidence(it, ref=ref, project_id=project_id, now=now),
                                 proposed_action_id=action_ids.get(i))
                for i, it in enumerate(items)]
    return F01Result(project_id=project_id, goal_text=goal_text, items=coverage, read_complete=read_complete)


def f01_answer(result: F01Result, titles: dict[str, str]) -> str:
    """Câu trả lời dựng TỪ kết quả có cấu trúc khi không có hạng mục CREATE (không parse văn bản LLM)."""
    lines = [f'Đối chiếu mục tiêu với {"toàn bộ" if result.read_complete else "phần đã đọc của"} Work Item trong project:']
    for item in result.items:
        refs = ', '.join(f'{titles.get(w, w)} ({w})' for w in item.work_item_refs)
        lines.append(f'- {_COVERAGE_TEXT[item.coverage]} — {item.goal_text}' + (f': {refs}' if refs else '')
                     + f'. {item.rationale}')
    lines.append('Không có hạng mục cần tạo mới; chưa có thay đổi nào trên Plane.')
    return '\n'.join(lines)
