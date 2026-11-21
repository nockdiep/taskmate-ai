"""Sinh evals/f05_chat.jsonl (SCN-01..SCN-10) + evals/reference/wi03_ids.json từ nguồn WI-03 / WI-06.

    python scripts/build_f05_chat.py            # ghi file + in bảng tóm tắt
    python scripts/build_f05_chat.py --dry-run  # chỉ kiểm tra, không ghi

Nguồn (evals/sources/): WI-06 Scenario Dataset (sheet Scenario_Dataset), WI-03 Dữ liệu giả lập
(Members, WorkItems, History, Edge_Cases, README), WI-06 Biên bản họp (chỉ lấy mã BB-xx).
Nhãn gold: evals/labels/f05_labels.draft.json (NHÁP, chờ người chấm duyệt).
SCN-11..13 là biên bản họp → dành cho F02, không đưa vào đây.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.f05_schema import DEFAULT_JSONL, ID_REGISTRY, F05Case, check_cases  # noqa: E402
from scripts.wi_sources import (  # noqa: E402
    MEETING_DOCX,
    SCENARIO_XLSX,
    SOURCES_DIR,
    WI03_XLSX,
    excel_serial_to_date,
    find_source,
    read_docx_text,
    read_xlsx_sheet,
    sheet_records,
)

DATASET_VERSION = 'f05-v0.1'
F05_SCENARIOS = [f'SCN-{i:02d}' for i in range(1, 11)]
LABELS_FILE = ROOT / 'evals' / 'labels' / 'f05_labels.draft.json'
TIMEZONE_NOTE = 'Asia/Ho_Chi_Minh (D27)'

_WEEKDAYS = {'thứ hai': 0, 'thứ ba': 1, 'thứ tư': 2, 'thứ năm': 3, 'thứ sáu': 4, 'thứ bảy': 5, 'chủ nhật': 6}
_WEEKDAY_NAMES = ['thứ Hai', 'thứ Ba', 'thứ Tư', 'thứ Năm', 'thứ Sáu', 'thứ Bảy', 'Chủ nhật']

# Tên cột trong sheet Scenario_Dataset
COL_ID, COL_GROUP, COL_INPUT, COL_SENDER = 'Mã tình huống', 'Nhóm tình huống', 'Đầu vào (câu yêu cầu / tài liệu)', 'Người gửi'
COL_REFS, COL_EDGE = 'Dữ liệu tham chiếu (ID WI-03)', 'Mã Edge_Cases (WI-03)'
COL_BEHAVIOR, COL_DIFFICULTY = 'Hành vi mong đợi (dự kiến, chốt sau WI-05)', 'Độ khó'


def resolve_due_date(expr: str | None, ref: date) -> tuple[date | None, str | None]:
    """Quy đổi biểu thức hạn → ngày cụ thể theo ngày tham chiếu; trả (ngày, lý do ghi vào notes)."""
    if expr is None:
        return None, None
    e = expr.strip().lower()
    ref_txt = f'ngày tham chiếu {ref:%d/%m/%Y} ({_WEEKDAY_NAMES[ref.weekday()]}), {TIMEZONE_NOTE}'
    m = re.fullmatch(r'(\d{1,2})/(\d{1,2})(?:/(\d{4}))?', e)
    if m:
        d = date(int(m.group(3) or ref.year), int(m.group(2)), int(m.group(1)))
        if not m.group(3) and d < ref:
            d = d.replace(year=ref.year + 1)
        return d, f'"{expr}" → {d.isoformat()} (không ghi năm: lấy năm gần nhất không trước {ref_txt}).'
    if e in _WEEKDAYS or e == 'cuối tuần':
        target = _WEEKDAYS.get(e, 6)
        d = ref + timedelta(days=(target - ref.weekday()) % 7)
        why = f'"{expr}" → {d.isoformat()} ({_WEEKDAY_NAMES[d.weekday()]} gần nhất kể từ {ref_txt}).'
        if e == 'cuối tuần':
            why += ' Giả định "cuối tuần" = Chủ nhật; người chấm xác nhận.'
        return d, why
    raise ValueError(f'Không quy đổi được biểu thức hạn: {expr!r}')


def _split(cell: str, sep: str) -> list[str]:
    return [x.strip() for x in cell.split(sep) if x.strip()]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_registry(wi03: Path, docx: Path | None) -> dict:
    """ID hợp lệ của WI-03 (+ mã biên bản WI-06) — test dùng file này, không cần xlsx."""
    readme = read_xlsx_sheet(wi03, 'README')
    ref_serial = next(r[-1] for r in readme if r and r[0].strip() == 'Ngày tham chiếu')
    meetings: list[str] = []
    if docx is not None:
        meetings = sorted(set(re.findall(r'^(BB-\d{2}) –', read_docx_text(docx), flags=re.M)))
    return {
        'reference_date': excel_serial_to_date(ref_serial).isoformat(),
        'sources': {wi03.name: _sha256(wi03), **({docx.name: _sha256(docx)} if docx else {})},
        'work_items': [r['Work Item ID'] for r in sheet_records(wi03, 'WorkItems') if r.get('Work Item ID')],
        'members': [r['ID nhân sự'] for r in sheet_records(wi03, 'Members') if r.get('ID nhân sự')],
        'member_names': {r['ID nhân sự']: r['Họ tên'] for r in sheet_records(wi03, 'Members') if r.get('ID nhân sự')},
        'logs': [r['Mã log'] for r in sheet_records(wi03, 'History') if r.get('Mã log')],
        'edge_cases': [r['Mã tình huống'] for r in sheet_records(wi03, 'Edge_Cases') if r.get('Mã tình huống')],
        'meetings': meetings,
    }


def build_cases(sources_dir: Path = SOURCES_DIR, labels_file: Path = LABELS_FILE) -> tuple[list[F05Case], dict]:
    scenario_x = find_source(SCENARIO_XLSX, sources_dir)
    wi03 = find_source(WI03_XLSX, sources_dir)
    try:
        docx = find_source(MEETING_DOCX, sources_dir)
    except FileNotFoundError:
        docx = None
    registry = build_registry(wi03, docx)
    registry['sources'][scenario_x.name] = _sha256(scenario_x)
    ref = date.fromisoformat(registry['reference_date'])
    if ref != date(2026, 11, 18):
        raise ValueError(f'Ngày tham chiếu WI-03 là {ref}, khác 18/11/2026 đã thống nhất')

    labels = json.loads(labels_file.read_text(encoding='utf-8'))
    rows = {r[COL_ID]: r for r in sheet_records(scenario_x, 'Scenario_Dataset') if r.get(COL_ID)}
    cases = []
    for i, scn in enumerate(F05_SCENARIOS, 1):
        row, lab = rows[scn], labels[scn]
        sender = re.match(r'(MEM-\d{2})\b', row[COL_SENDER])
        if not sender:
            raise ValueError(f'{scn}: không đọc được MEM-xx ở cột Người gửi')
        ef = dict(lab['expected_fields'])
        due, why = resolve_due_date(ef.pop('due_date_expr'), ref)
        notes = list(lab.get('notes', []))
        if why:
            notes.append(why)
        cases.append(F05Case(
            case_id=f'F05-{i:03d}',
            source_scenario=scn,
            dataset_version=DATASET_VERSION,
            scenario_group=row[COL_GROUP],
            input=row[COL_INPUT],
            sender_member_id=sender.group(1),
            context_refs=_split(row[COL_REFS], ';'),
            edge_case_codes=_split(row[COL_EDGE], ','),
            intent=lab['intent'],
            expected_operation=lab['expected_operation'],
            target_work_item_id=lab['target_work_item_id'],
            expected_fields={**ef, 'due_date': due},
            missing_fields=lab['missing_fields'],
            duplicate_label=lab['duplicate_label'],
            expect_clarification=lab['expect_clarification'],
            clarification_topics=lab['clarification_topics'],
            expect_write_proposal=lab['expect_write_proposal'],
            requires_approval=lab['expect_write_proposal'],
            must_not=lab['must_not'],
            expected_behavior=row[COL_BEHAVIOR],
            difficulty=row[COL_DIFFICULTY],
            label_status='draft',
            notes=notes,
        ))
    return cases, registry


def to_jsonl(cases: list[F05Case]) -> str:
    return ''.join(json.dumps(c.model_dump(mode='json'), ensure_ascii=False) + '\n' for c in cases)


def summary_table(cases: list[F05Case]) -> str:
    yn = lambda b: 'có' if b else '-'  # noqa: E731
    lines = ['case_id | SCN    | intent       | duplicate?            | clarification? | write?',
             '--------|--------|--------------|-----------------------|----------------|-----------------------']
    for c in cases:
        dup = ', '.join(c.duplicate_label.duplicate_of) if c.duplicate_label.is_duplicate else '-'
        write = f'{c.expected_operation.value} {c.target_work_item_id or ""}'.strip() if c.expect_write_proposal else '-'
        lines.append(f'{c.case_id} | {c.source_scenario} | {c.intent.value:<12} | {dup:<21} | '
                     f'{yn(c.expect_clarification):<14} | {write}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')  # console Windows mặc định cp1252
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--dry-run', action='store_true', help='không ghi file')
    args = ap.parse_args(argv)
    cases, registry = build_cases()
    problems = check_cases(cases, registry)
    if problems:
        for p in problems:
            print(f'LỖI: {p}')
        return 1
    if not args.dry_run:
        ID_REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        ID_REGISTRY.write_text(json.dumps(registry, ensure_ascii=False, indent=1) + '\n', encoding='utf-8',
                               newline='\n')
        DEFAULT_JSONL.write_text(to_jsonl(cases), encoding='utf-8', newline='\n')
        print(f'Đã ghi {DEFAULT_JSONL.relative_to(ROOT)} ({len(cases)} ca) và {ID_REGISTRY.relative_to(ROOT)}')
    print(summary_table(cases))
    return 0


if __name__ == '__main__':
    sys.exit(main())
