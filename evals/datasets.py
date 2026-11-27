"""Loader chung cho các bộ eval có nhãn (đặc tả v7.2 §11.2–11.3).

    from evals.datasets import load_dataset, check_dataset, summarize
    cases = load_dataset('f03')

CLI:  python -m evals.datasets            # in số ca từng bộ + bảng tag → số ca
      python -m evals.datasets --check    # thêm kiểm tra ID tham chiếu với seed; exit 1 nếu có lỗi
"""
from __future__ import annotations

import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, ValidationError

from evals import agent_policy_schema, f01_schema, f02_schema, f03_schema, f05_schema

MIN_CASES = 10  # §11.3 "Tối thiểu để nộp"


@dataclass(frozen=True)
class DatasetSpec:
    name: str
    path: Path
    model: type[BaseModel]
    check: Callable[[list], list[str]]   # danh sách vấn đề (rỗng = hợp lệ)
    tag_field: str | None                 # trường dùng cho bảng tag


def _check_f03(cases):
    seed = f03_schema.load_seed()
    return f03_schema.check_seed(seed, f03_schema.load_wi03_registry()) + f03_schema.check_cases(cases, seed)


DATASETS: dict[str, DatasetSpec] = {
    'f01': DatasetSpec('f01', f01_schema.DEFAULT_JSONL, f01_schema.F01Case,
                       f01_schema.check_cases, 'tags'),
    'f02': DatasetSpec('f02', f02_schema.DEFAULT_JSONL, f02_schema.F02Case,
                       lambda cs: f02_schema.check_cases(cs, f02_schema.load_registry()), None),
    'f03': DatasetSpec('f03', f03_schema.DEFAULT_JSONL, f03_schema.F03Case, _check_f03, 'tags'),
    'f05': DatasetSpec('f05', f05_schema.DEFAULT_JSONL, f05_schema.F05Case,
                       lambda cs: f05_schema.check_cases(cs, f05_schema.load_registry()), 'edge_case_codes'),
    'agent_policy': DatasetSpec('agent_policy', agent_policy_schema.DEFAULT_JSONL, agent_policy_schema.AgentPolicyCase,
                                lambda cs: agent_policy_schema.check_cases(cs, f03_schema.load_seed()), 'tags'),
}


def load_jsonl(path: Path, model: type[BaseModel]) -> list:
    """Parse từng dòng bằng model (extra=forbid); lỗi ghi rõ file:dòng."""
    out = []
    for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            out.append(model.model_validate_json(line))
        except ValidationError as e:
            raise ValueError(f'{path.name}:{n}: {e}') from e
    return out


def load_dataset(name: str, path: Path | None = None) -> list:
    spec = DATASETS[name]
    return load_jsonl(path or spec.path, spec.model)


def check_dataset(name: str, cases: list | None = None) -> list[str]:
    spec = DATASETS[name]
    cases = load_dataset(name) if cases is None else cases
    problems = list(spec.check(cases))
    if len(cases) < MIN_CASES:
        problems.append(f'{name}: {len(cases)} ca < tối thiểu {MIN_CASES} (§11.3)')
    missing_status = [c.case_id for c in cases if getattr(c, 'label_status', None) not in ('draft', 'reviewed', 'final')]
    if missing_status:
        problems.append(f'{name}: ca thiếu label_status: {missing_status}')
    return problems


def tag_counts(name: str, cases: list) -> Counter:
    field = DATASETS[name].tag_field
    c: Counter = Counter()
    if field:
        for case in cases:
            c.update(set(getattr(case, field)))
    return c


def summarize(names: list[str] | None = None) -> dict[str, dict]:
    out = {}
    for name in names or list(DATASETS):
        cases = load_dataset(name)
        out[name] = {'n': len(cases), 'tags': tag_counts(name, cases),
                     'label_status': Counter(c.label_status for c in cases),
                     'dataset_version': sorted({c.dataset_version for c in cases})}
        if name == 'agent_policy':
            out[name]['category'] = Counter(c.category for c in cases)
        if name in ('f03', 'agent_policy'):
            out[name]['spec_refs'] = Counter(r for c in cases for r in set(c.spec_refs))
    return out


def format_summary(summary: dict[str, dict]) -> str:
    lines = ['Bộ eval        n   dataset_version   label_status']
    for name, s in summary.items():
        lines.append(f'{name:<13}{s["n"]:>3}   {",".join(s["dataset_version"]):<17} {dict(s["label_status"])}')
    for name, s in summary.items():
        for key in ('category', 'spec_refs', 'tags'):
            counter = s.get(key)
            if not counter:
                continue
            lines.append('')
            lines.append(f'[{name}] {key} → số ca')
            width = max(len(k) for k in counter)
            for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])):
                lines.append(f'  {k:<{width}}  {v}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    argv = sys.argv[1:] if argv is None else argv
    rc = 0
    if '--check' in argv:
        for name in DATASETS:
            try:
                problems = check_dataset(name)
            except ValueError as e:
                problems = [str(e)]
            for p in problems:
                print(f'LỖI [{name}]: {p}')
            rc |= bool(problems)
    print(format_summary(summarize()))
    return rc


if __name__ == '__main__':
    sys.exit(main())
