"""WI-07 mutation runner — bằng chứng các guard quan trọng được test phát hiện khi bị cố tình bỏ.

Chạy:  python tests/wi07_mutation_runner.py [--out <file>]
Mỗi mutant chạy trên BẢN SAO TẠM ngoài repo (tempfile), không sửa working tree. Không gọi Plane, không cần mạng.
Tên file không bắt đầu bằng `test_` nên pytest không tự thu thập.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
F = 'plane/mcp_read_adapter.py'
TESTS = ['tests/test_plane_read_adapter.py', 'tests/test_plane_wi07_regressions.py',
         'tests/test_plane_h01_scope_rows.py', 'tests/test_plane_round2_regressions.py',
         'tests/test_plane_round3_regressions.py', 'tests/test_plane_r3b01_identity.py',
         'tests/test_plane_gate_check.py']

# (tên, [(file, chuỗi gốc, chuỗi thay)]) — chuỗi gốc phải xuất hiện đúng 1 lần.
MUTANTS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ('H-02 deadline: wait without deadline',
     [(F, 'outcome.result(timeout=max(0.0, deadline - time.monotonic()))', 'outcome.result()')]),
    ('H-02 deadline: drop post-result checks', [
        (F, "            if time.monotonic() > deadline:\n                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract}: kết quả đến sau deadline')\n", ''),
        (F, "            if time.monotonic() > deadline:\n                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract}: quá deadline khi hoàn tất')\n", '')]),
    ('H-02 deadline: no abandon/cancel on timeout', [(F, '                abandon()           #', '                pass                #')]),
    ('H-02 inflight: no cap', [(F, 'if self._inflight >= self._max_inflight:', 'if False:')]),
    ('H-05 no deadline check before transport', [
        (F, "        if self._deadline_passed():\n            raise PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi gọi transport')\n        try:", "        try:"),
        (F, "                if self._deadline_passed():\n                    raise PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi gọi transport')\n", '')]),
    ('H-05 authorization back on caller thread (sync, before deadline)',
     [(F, '        future = self._authz.submit(self._actor_projects, actor_scope)  # type: ignore[arg-type]',
          '        future = concurrent.futures.Future(); future.set_result(frozenset(self._actor_projects(actor_scope)))')]),
    ('H-05 no deadline check when starting task',
     [(F, '            if time.monotonic() >= deadline:  # H-05', '            if False:  # H-05')]),
    ('H-06 no deferred cleanup after late task',
     [(F, '                self._maybe_idle()  # H-06', '                pass  # H-06')]),
    ('M-03 no transport-level limit',
     [(F, 'self._transport_slots = asyncio.Semaphore(max_transport_calls)', 'self._transport_slots = asyncio.Semaphore(10 ** 6)')]),
    ('L-02 no application timeout ceiling',
     [(F, 'or timeout_s <= 0 or timeout_s > self._max_timeout_s:', 'or timeout_s <= 0:')]),
    ('H-01 scope: skip row ownership', [(F, "        for row in rows:\n            owner = row.get('project')",
                                         "        return\n        for row in rows:\n            owner = row.get('project')")]),
    ('scope: skip deployment project check', [(F, 'if project_id not in self._allowed:', 'if False:')]),
    ('H-03 pagination: no consistency check',
     [(F, 'if n > total or (n < total and more is False) or (n == total and more is True):', 'if False:')]),
    ('H-03 pagination: accept bad numeric types',
     [(F, 'if isinstance(value, bool) or not isinstance(value, int) or value < 0:', 'if False:')]),
    ('H-03 pagination: ignore count', [(F, 'if count is not None and count != n:', 'if False:')]),
    ('H-03 pagination: missing total = complete',
     [(F, '    if total is None:\n        return rows, False', '    if total is None:\n        return rows, more is False')]),
    ('H-04 membership: no source -> workspace', [(F, '                raise _Incomplete()  # trước transport', '                pass  # trước transport')]),
    ('H-04 membership: return all workspace members', [(F, "for r in rows if r['id'] in member_ids]", 'for r in rows]')]),
    ('H-04 membership: ignore missing members', [(F, 'if missing and workspace_complete:', 'if False:')]),
    ('G07 allowlist: disabled', [(F, 'if name not in self._allowlist:', 'if False:')]),
    ('M-01 dedupe: merge conflicting duplicates', [(F, 'elif prev != row:', 'elif False:')]),
    ('L-01 validation: accept non-str query', [(F, 'if query is not None and not isinstance(query, str):', 'if False:')]),
    ('R3-B01 identity: skip sequence_id check on detail',
     [(F, "        if _sequence_number(raw.get('sequence_id')) != expected:", '        if False:')]),
    ('R3-B01 identity: lenient readable-ID parsing (match + \\d)',
     [(F, "_READABLE_ID_RE = re.compile(r'([A-Za-z0-9]+)-([1-9][0-9]*)', re.ASCII)",
          "_READABLE_ID_RE = re.compile(r'^([A-Za-z0-9]+)-(\\d+)$')"),
      (F, 'm = _READABLE_ID_RE.fullmatch(work_item_id)', 'm = _READABLE_ID_RE.match(work_item_id)'),
      (F, 'sequence_id = int(m.group(2))', 'sequence_id = int(m.group(2))  # noqa')]),
]


def run(out: Path | None, only: str | None = None) -> int:
    selected = [(n, e) for n, e in MUTANTS if not only or only in n]
    lines = [f'# WI-07 mutation run {datetime.now(timezone.utc).isoformat(timespec="seconds")} '
             f'python={sys.version.split()[0]} only={only!r}', f'# tests: {" ".join(TESTS)}']
    killed = 0
    with tempfile.TemporaryDirectory(prefix='wi07-mut-') as tmp:
        for i, (name, edits) in enumerate(selected):
            work = Path(tmp) / f'm{i:02d}'
            for sub in ('plane', 'shared', 'executor', 'tests', 'fixtures'):
                shutil.copytree(REPO / sub, work / sub, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy(REPO / 'pyproject.toml', work / 'pyproject.toml')
            for path, old, new in edits:
                p = work / path
                text = p.read_text(encoding='utf-8')
                if text.count(old) != 1:
                    raise SystemExit(f'mutant "{name}": pattern xuất hiện {text.count(old)} lần (code đã đổi?)')
                p.write_text(text.replace(old, new), encoding='utf-8')
            r = subprocess.run([sys.executable, '-m', 'pytest', '-o', 'addopts=', '-q', '-p', 'no:cacheprovider', *TESTS],
                               cwd=work, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=900)
            summary = (r.stdout.strip().splitlines() or ['?'])[-1]
            status = 'KILLED' if r.returncode != 0 else 'SURVIVED'
            killed += status == 'KILLED'
            line = f'{status:8} | {name} | {summary}'
            print(line, flush=True)
            lines.append(line)
            shutil.rmtree(work, ignore_errors=True)
    lines.append(f'# killed {killed}/{len(selected)}')
    print(lines[-1])
    if out:
        out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return 0 if killed == len(selected) else 1


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path)
    ap.add_argument('--only', help='chỉ chạy mutant có tên chứa chuỗi này (vd. "R3-B01")')
    args = ap.parse_args()
    raise SystemExit(run(args.out, args.only))
