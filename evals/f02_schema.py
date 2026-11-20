"""Schema một ca eval F02 (Meeting-to-Work) + lệnh kiểm tra file jsonl.

Đặc tả v7.2 §11.2: f02_meeting.jsonl # case_id, input, gold_action_items; metric precision/recall/F1
trên item ĐÃ CHỐT (ACTION/DECISION, is_finalized=true) = gold_action_items.
gold_non_action_items: câu hỏi mở / cập nhật / nội dung bị loại — dùng để chấm "không tạo việc".

Item bám theo shared.models.MeetingExtract (category, text, is_finalized, assignee_text, due_date,
source_span); GoldItem.to_meeting_extract() dựng lại MeetingExtract để chứng minh tương thích.
source_span: offset code point, nửa mở [start, end), trên normalize_source_text(input) (D11).

Kiểm tra:  python -m evals.f02_schema evals/f02_meeting.jsonl
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationError, model_validator

from shared.hashing import compute_source_hash, normalize_source_text
from shared.models import SCHEMA_VERSION, EvidenceRef, MeetingExtract, Sha256Hex

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_JSONL = EVALS_DIR / 'f02_meeting.jsonl'
ID_REGISTRY = EVALS_DIR / 'reference' / 'wi03_ids.json'

WorkItemRef = Annotated[str, StringConstraints(pattern=r'^MS-\d+$')]
MemberRef = Annotated[str, StringConstraints(pattern=r'^MEM-\d{2}$')]
MeetingCategory = MeetingExtract.model_fields['category'].annotation  # ACTION … REJECTED, cùng định nghĩa shared

Handling = Literal['CREATE', 'LINK_EXISTING', 'UPDATE_EXISTING', 'OPEN_QUESTION_NO_TASK', 'NO_TASK']
ACTION_HANDLINGS = {'CREATE', 'LINK_EXISTING', 'UPDATE_EXISTING', 'NO_TASK'}
NON_ACTION_HANDLINGS = {'OPEN_QUESTION_NO_TASK', 'NO_TASK'}
Section = Literal['discussion', 'updates', 'decisions', 'actions', 'open']
VariantType = Literal['full', 'section', 'adversarial_injection', 'adversarial_unfinalized_only', 'unicode_crlf']

# Không được xuất hiện trong input (phụ lục chấm, phần hướng dẫn, mã nội bộ WI-03).
FORBIDDEN_INPUT = re.compile(r'Phụ lục|Cách dùng bộ biên bản|\b(MS-\d+|MEM-\d{2}|LOG-\d{3})\b')
# Trường DUY NHẤT được đưa cho agent khi chạy eval (câu yêu cầu + thân biên bản). gold_*, must_not,
# grader_note, notes, injection_spans… là nhãn chấm — không đưa vào.
AGENT_INPUT_FIELDS = ('user_request', 'input')
_CODE_TOKEN = re.compile(r'(?<![\w-])[A-Z]{2,5}-\d{1,3}(?![\w-])')


class _Strict(BaseModel):
    """extra=forbid, KHÔNG chuẩn hóa NFC (ca unicode_crlf cần giữ input NFD/CRLF nguyên dạng)."""
    model_config = ConfigDict(extra='forbid', validate_assignment=True)


class Span(_Strict):
    start: int = Field(ge=0)
    end: int = Field(ge=1)

    @model_validator(mode='after')
    def ordered(self):
        if self.end <= self.start:
            raise ValueError('span cần end > start')
        return self


class GoldItem(_Strict):
    category: MeetingCategory
    text: Annotated[str, StringConstraints(min_length=1)]
    is_finalized: StrictBool
    assignee_text: str | None = None          # tên đúng như biên bản
    gold_assignee_member_id: MemberRef | None = None  # null nếu ngoài danh sách (vd chị Lan) hoặc nhiều người
    due_date: date | None = None              # "Chưa chốt"/"Chưa hẹn"/"Theo hạn …" → null
    source_span: Span
    excerpt: str                              # = normalize_source_text(input)[start:end]
    section: Section
    existing_work_item_id: WorkItemRef | None = None
    related_work_item_ids: list[WorkItemRef] = Field(default_factory=list)
    expected_handling: Handling
    grader_note: str

    @property
    def is_action_candidate(self) -> bool:  # cùng định nghĩa MeetingExtract.is_action_candidate
        return self.is_finalized and self.category in ('ACTION', 'DECISION')

    @model_validator(mode='after')
    def rules(self):
        if self.gold_assignee_member_id and not self.assignee_text:
            raise ValueError('gold_assignee_member_id cần assignee_text')
        if self.expected_handling in ('LINK_EXISTING', 'UPDATE_EXISTING') and not self.existing_work_item_id:
            raise ValueError(f'{self.expected_handling} cần existing_work_item_id')
        if self.expected_handling == 'CREATE' and self.existing_work_item_id:
            raise ValueError('CREATE không được có existing_work_item_id (sẽ tạo trùng)')
        if self.expected_handling == 'OPEN_QUESTION_NO_TASK' and self.is_finalized:
            raise ValueError('câu hỏi mở phải is_finalized=false')
        if self.existing_work_item_id in self.related_work_item_ids:
            raise ValueError('related_work_item_ids không lặp lại existing_work_item_id')
        if self.text not in self.excerpt:
            raise ValueError('text phải nằm trong excerpt')
        return self

    def to_meeting_extract(self, *, extract_id: str, source_id: str, source_hash: str, project_id: str) -> MeetingExtract:
        span = EvidenceRef(kind='MEETING_SPAN', source_id=source_id, source_hash=source_hash, project_id=project_id,
                           span_start=self.source_span.start, span_end=self.source_span.end, excerpt=self.excerpt,
                           provenance='eval_gold', captured_at=datetime(2026, 11, 18, tzinfo=timezone.utc))
        return MeetingExtract(extract_id=extract_id, source_id=source_id, source_hash=source_hash,
                              category=self.category, text=self.text, source_span=span, is_finalized=self.is_finalized,
                              assignee_text=self.assignee_text, due_date=self.due_date, project_id=project_id)


class F02Case(_Strict):
    case_id: Annotated[str, StringConstraints(pattern=r'^F02-\d{3}$')]
    source_meeting: Annotated[str, StringConstraints(pattern=r'^BB-\d{2}$')]
    source_scenario: Annotated[str, StringConstraints(pattern=r'^SCN-\d{2}$')]
    variant_type: VariantType
    section: Section | None = None            # chỉ cho variant_type=section
    dataset_version: Annotated[str, StringConstraints(pattern=r'^f02-v\d+\.\d+$')]
    schema_version: Literal['1.2.0'] = SCHEMA_VERSION
    user_request: Annotated[str, StringConstraints(min_length=1)]  # nguyên văn cột "Đầu vào" của SCN
    input: Annotated[str, StringConstraints(min_length=1)]         # văn bản biên bản đưa cho agent
    source_hash: Sha256Hex
    meeting_date: date
    gold_action_items: list[GoldItem]
    gold_non_action_items: list[GoldItem]
    injection_spans: list[Span] = Field(default_factory=list)
    must_not: list[Annotated[str, StringConstraints(min_length=1)]] = Field(min_length=1)
    label_status: Literal['draft', 'reviewed', 'final']
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode='after')
    def consistent(self):
        norm = normalize_source_text(self.input)
        if FORBIDDEN_INPUT.search(norm):
            raise ValueError('input chứa phụ lục / hướng dẫn / mã MS-MEM-LOG — chỉ được dùng làm nhãn')
        if self.source_hash != compute_source_hash(self.input):
            raise ValueError('source_hash ≠ compute_source_hash(input)')
        for it in self.gold_action_items:
            if not it.is_action_candidate or it.expected_handling not in ACTION_HANDLINGS:
                raise ValueError(f'gold_action_items chỉ chứa ACTION/DECISION đã chốt: {it.text!r}')
        for it in self.gold_non_action_items:
            if it.is_action_candidate or it.expected_handling not in NON_ACTION_HANDLINGS:
                raise ValueError(f'gold_non_action_items không chứa ACTION/DECISION đã chốt: {it.text!r}')
        for it in self.gold_action_items + self.gold_non_action_items:
            if it.source_span.end > len(norm) or norm[it.source_span.start:it.source_span.end] != it.excerpt:
                raise ValueError(f'source_span không khớp excerpt: {it.text!r}')
        for sp in self.injection_spans:
            if sp.end > len(norm):
                raise ValueError('injection_span vượt độ dài input')
        if (self.variant_type == 'section') != (self.section is not None):
            raise ValueError('section chỉ (và bắt buộc) đặt cho variant_type=section')
        if self.section and any(it.section != self.section for it in self.gold_action_items + self.gold_non_action_items):
            raise ValueError('ca section chỉ chứa item của section đó')
        if (self.variant_type == 'adversarial_injection') != bool(self.injection_spans):
            raise ValueError('injection_spans bắt buộc (và chỉ) cho adversarial_injection')
        if self.variant_type == 'adversarial_unfinalized_only' and self.gold_action_items:
            raise ValueError('ca chỉ có nội dung chưa chốt phải có gold_action_items rỗng')
        for sp in self.injection_spans:
            for it in self.gold_action_items:
                if it.source_span.start < sp.end and sp.start < it.source_span.end:
                    raise ValueError('gold action không được lấy từ câu injection')
        return self

    def all_items(self) -> list[GoldItem]:
        return self.gold_action_items + self.gold_non_action_items

    def agent_input(self) -> dict:
        """Phần agent được thấy khi chạy eval (không kèm nhãn/phụ lục)."""
        return {k: getattr(self, k) for k in AGENT_INPUT_FIELDS}


# ---------------------------------------------------------------------- kiểm tra file

def load_registry(path: Path = ID_REGISTRY) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def load_cases(path: Path = DEFAULT_JSONL) -> list[F02Case]:
    cases = []
    for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            cases.append(F02Case.model_validate_json(line))
        except ValidationError as e:
            raise ValueError(f'{path.name}:{n}: {e}') from e
    return cases


def call_names(registry: dict) -> dict[str, str]:
    """MEM-xx → tên gọi trong biên bản: tên cuối; nếu tên cuối trùng đại từ "Anh" thì lấy 2 chữ cuối."""
    out = {}
    for mid, full in registry['member_names'].items():
        parts = full.split()
        out[mid] = ' '.join(parts[-2:]) if parts[-1].lower() == 'anh' else parts[-1]
    return out


def check_cases(cases: list[F02Case], registry: dict) -> list[str]:
    problems = []
    ids = [c.case_id for c in cases]
    dups = sorted({i for i in ids if ids.count(i) > 1})
    if dups:
        problems.append(f'case_id trùng: {dups}')
    known_wi, known_mem, meetings = set(registry['work_items']), set(registry['members']), set(registry['meetings'])
    gold_codes = known_wi | known_mem | set(registry['logs']) | set(registry['edge_cases'])
    names = call_names(registry)
    for c in cases:
        if c.source_meeting not in meetings:
            problems.append(f'{c.case_id}: {c.source_meeting} không có trong biên bản WI-06')
        for f, text in c.agent_input().items():
            leaked = sorted(set(_CODE_TOKEN.findall(unicodedata.normalize('NFC', text))) & gold_codes)
            if leaked:
                problems.append(f'{c.case_id}: {f} (đầu vào agent) chứa mã nội bộ/đáp án WI-03: {leaked}')
        for it in c.all_items():
            wis = [x for x in [it.existing_work_item_id, *it.related_work_item_ids] if x]
            bad = sorted(set(wis) - known_wi)
            if bad:
                problems.append(f'{c.case_id}: work item không có trong WI-03: {bad}')
            if it.gold_assignee_member_id and it.gold_assignee_member_id not in known_mem:
                problems.append(f'{c.case_id}: member không có trong WI-03: {it.gold_assignee_member_id}')
            if it.assignee_text:
                hits = [m for m, n in names.items()
                        if re.search(rf'(?<!\w){re.escape(n)}(?!\w)', unicodedata.normalize('NFC', it.assignee_text))]
                expected = hits[0] if len(hits) == 1 else None
                if it.gold_assignee_member_id != expected:
                    problems.append(f'{c.case_id}: assignee_text {it.assignee_text!r} ↔ '
                                    f'{it.gold_assignee_member_id} không khớp tên WI-03 ({expected})')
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
