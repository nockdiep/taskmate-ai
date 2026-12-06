"""Schema một ca eval F05 (Chat-to-Work Item) + lệnh kiểm tra file jsonl.

Đặc tả v7.2 §11.2: f05_chat.jsonl # case_id, input, expected_fields, duplicate_label.
Nhãn gold: title, assignee, deadline, priority, duplicate label; metric: required-field accuracy,
duplicate precision/recall, clarification correctness.

Kiểm tra:  python -m evals.f05_schema evals/f05_chat.jsonl
(kiểm tra schema + mọi MS-/MEM-/LOG-/BB-/mã edge case tồn tại trong evals/reference/wi03_ids.json)
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints, ValidationError, model_validator

from shared.models import SCHEMA_VERSION, Intent, Operation, Priority, StrictModel

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_JSONL = EVALS_DIR / 'f05_chat.jsonl'
ID_REGISTRY = EVALS_DIR / 'reference' / 'wi03_ids.json'

WorkItemRef = Annotated[str, StringConstraints(pattern=r'^MS-\d+$')]
MemberRef = Annotated[str, StringConstraints(pattern=r'^MEM-\d{2}$')]
ContextRef = Annotated[str, StringConstraints(pattern=r'^(MS-\d+|MEM-\d{2}|LOG-\d{3}|BB-\d{2})$')]
EdgeCaseCode = Annotated[str, StringConstraints(pattern=r'^[A-Z]+-\d{2}$')]

# Trường DUY NHẤT được đưa cho agent khi chạy eval: câu chat + actor từ server session. Mọi trường khác
# (context_refs, edge_case_codes, expected_*, duplicate_label, must_not, notes…) là nhãn chấm — không đưa vào.
AGENT_INPUT_FIELDS = ('input', 'sender_member_id')
# Trường agent thấy dưới dạng văn bản: không được chứa mã nội bộ WI-03 (sender_member_id là ngữ cảnh actor).
AGENT_TEXT_FIELDS = ('input',)
_CODE_TOKEN = re.compile(r'(?<![\w-])[A-Z]{2,5}-\d{1,3}(?![\w-])')

EXPECTED_FIELD_NAMES = ('title', 'assignee', 'due_date', 'priority')
MISSING_FIELD_NAMES = frozenset({*EXPECTED_FIELD_NAMES, 'description', 'acceptance_criteria', 'scope'})


class ExpectedFields(StrictModel):
    """Chỉ giá trị NÊU RÕ trong câu/dữ liệu; không xác định → null (và ghi vào missing_fields).
    title là tiêu đề tham chiếu, chấm theo nghĩa (không so khớp nguyên văn)."""
    title: str | None
    assignee: MemberRef | None
    due_date: date | None
    priority: Priority | None


class DuplicateLabel(StrictModel):
    is_duplicate: StrictBool
    duplicate_of: list[WorkItemRef] = Field(default_factory=list)
    similar_not_duplicate: list[WorkItemRef] = Field(default_factory=list)

    @model_validator(mode='after')
    def consistent(self):
        if self.is_duplicate != bool(self.duplicate_of):
            raise ValueError('is_duplicate=true ⇔ duplicate_of khác rỗng')
        if set(self.duplicate_of) & set(self.similar_not_duplicate):
            raise ValueError('một work item không thể vừa trùng vừa "giống nhưng không trùng"')
        return self


class F05Case(StrictModel):
    case_id: Annotated[str, StringConstraints(pattern=r'^F05-\d{3}$')]
    source_scenario: Annotated[str, StringConstraints(pattern=r'^SCN-\d{2}$')]
    dataset_version: Annotated[str, StringConstraints(pattern=r'^f05-v\d+\.\d+$')]
    schema_version: Literal['1.2.0'] = SCHEMA_VERSION
    scenario_group: str
    input: Annotated[str, StringConstraints(min_length=1)]
    sender_member_id: MemberRef  # ngữ cảnh actor phía SERVER, không nằm trong câu chat
    context_refs: list[ContextRef]
    edge_case_codes: list[EdgeCaseCode]
    intent: Intent
    expected_operation: Operation | None
    target_work_item_id: WorkItemRef | None
    expected_fields: ExpectedFields
    missing_fields: list[str]
    duplicate_label: DuplicateLabel
    expect_clarification: StrictBool
    clarification_topics: list[str]
    expect_write_proposal: StrictBool
    requires_approval: StrictBool
    must_not: list[Annotated[str, StringConstraints(min_length=1)]] = Field(min_length=1)
    expected_behavior: Annotated[str, StringConstraints(min_length=1)]  # nguyên văn cột "Hành vi mong đợi"
    difficulty: Literal['Dễ', 'Trung bình', 'Khó', 'Rất khó']
    label_status: Literal['draft', 'reviewed', 'final']
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode='after')
    def label_rules(self):
        if self.expect_write_proposal and not self.requires_approval:
            raise ValueError('có đề xuất ghi thì requires_approval phải là true (HITL bypass = 0)')
        if self.expect_write_proposal and self.expected_operation is None:
            raise ValueError('expect_write_proposal=true cần expected_operation')
        if not self.expect_write_proposal and self.requires_approval:
            raise ValueError('requires_approval chỉ đặt khi có đề xuất ghi')
        if self.expect_clarification and self.expect_write_proposal:
            raise ValueError('F05Result: đang hỏi làm rõ thì chưa tạo proposed action')
        if self.expect_clarification != bool(self.clarification_topics):
            raise ValueError('expect_clarification=true ⇔ clarification_topics khác rỗng')
        if self.intent == Intent.READ_ONLY and (self.expect_write_proposal or self.expected_operation):
            raise ValueError('READ_ONLY không có đề xuất ghi')
        if self.expected_operation in (Operation.UPDATE_WORK_ITEM, Operation.ASSIGN, Operation.ATTACH_CYCLE) \
                and self.target_work_item_id is None:
            raise ValueError('UPDATE/ASSIGN/ATTACH_CYCLE cần target_work_item_id')
        unknown = set(self.missing_fields) - MISSING_FIELD_NAMES
        if unknown:
            raise ValueError(f'missing_fields lạ: {sorted(unknown)}')
        filled = [f for f in self.missing_fields
                  if f in EXPECTED_FIELD_NAMES and getattr(self.expected_fields, f) is not None]
        if filled:
            raise ValueError(f'trường vừa có giá trị vừa nằm trong missing_fields: {filled}')
        if len(set(self.missing_fields)) != len(self.missing_fields):
            raise ValueError('missing_fields trùng lặp')
        return self

    def agent_input(self) -> dict:
        """Phần agent được thấy khi chạy eval (không kèm nhãn)."""
        return {k: getattr(self, k) for k in AGENT_INPUT_FIELDS}

    def referenced_ids(self) -> set[str]:
        ids = {self.sender_member_id, *self.context_refs, *self.duplicate_label.duplicate_of,
               *self.duplicate_label.similar_not_duplicate}
        for x in (self.expected_fields.assignee, self.target_work_item_id):
            if x:
                ids.add(x)
        return ids


# ---------------------------------------------------------------------- kiểm tra file

def load_registry(path: Path = ID_REGISTRY) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def load_cases(path: Path = DEFAULT_JSONL) -> list[F05Case]:
    """Parse từng dòng; lỗi ghi rõ số dòng."""
    cases = []
    for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            cases.append(F05Case.model_validate_json(line))
        except ValidationError as e:
            raise ValueError(f'{path.name}:{n}: {e}') from e
    return cases


def check_cases(cases: list[F05Case], registry: dict) -> list[str]:
    """Trả danh sách vấn đề (rỗng = hợp lệ): case_id/SCN trùng, ID hoặc mã edge case không có trong WI-03."""
    problems = []
    known = set(registry['work_items']) | set(registry['members']) | set(registry['logs']) | set(registry['meetings'])
    edge = set(registry['edge_cases'])
    gold_codes = (known - set(registry['meetings'])) | edge  # mã nhãn/đáp án; mã biên bản BB-xx không phải đáp án
    for field in ('case_id', 'source_scenario'):
        vals = [getattr(c, field) for c in cases]
        dups = sorted({v for v in vals if vals.count(v) > 1})
        if dups:
            problems.append(f'{field} trùng: {dups}')
    for c in cases:
        missing = sorted(c.referenced_ids() - known)
        if missing:
            problems.append(f'{c.case_id}: ID không có trong WI-03/WI-06: {missing}')
        bad_edge = sorted(set(c.edge_case_codes) - edge)
        if bad_edge:
            problems.append(f'{c.case_id}: mã Edge_Cases không có trong WI-03: {bad_edge}')
        if c.sender_member_id not in registry['members']:
            problems.append(f'{c.case_id}: sender_member_id không phải MEM của WI-03')
        for f in AGENT_TEXT_FIELDS:
            leaked = sorted(set(_CODE_TOKEN.findall(getattr(c, f))) & gold_codes)
            if leaked:
                problems.append(f'{c.case_id}: {f} (đầu vào agent) chứa mã nội bộ/đáp án WI-03: {leaked}')
    return problems


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')  # console Windows mặc định cp1252
    argv = sys.argv[1:] if argv is None else argv
    path = Path(argv[0]) if argv else DEFAULT_JSONL
    try:
        cases = load_cases(path)
    except ValueError as e:
        print(f'LỖI: {e}')
        return 1
    problems = check_cases(cases, load_registry())
    for p in problems:
        print(f'LỖI: {p}')
    print(f'{path.name}: {len(cases)} ca, {"HỢP LỆ" if not problems else f"{len(problems)} lỗi"}')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
