"""Nghiệm thu Proactive bằng Claude Sonnet 5.5 (READ-only, không ghi Plane):
    python scripts/acceptance_proactive_claude.py [P01 P02 P03 P07]
Phân tích MỘT cảnh báo cho mỗi loại được chọn (mặc định: tất cả); in trace: công cụ Agent chọn, số bước, token (gồm
cache), thời gian, kết luận, grounding và CHI PHÍ ƯỚC TÍNH. Tắt phân tích tự động (không tốn token lúc đồng bộ);
mặc định LLM_EFFORT=medium nếu chưa đặt. Dừng khi tổng chi phí ước tính vượt TASKMATE_ACCEPT_BUDGET_USD (mặc định 1.5)."""
import json
import os
import sys
import tempfile
import time
from collections import Counter

# Giá Claude Sonnet 5.5 (USD / 1M token) theo tài liệu Anthropic: input 2, output 10 (gồm thinking), cache read 0.10,
# cache write 5 phút 2.50. input_tokens của API KHÔNG gồm phần đọc/ghi cache.
PRICE = {'in': 2.0, 'out': 10.0, 'cache_read': 0.10, 'cache_write': 2.50}


def estimate_cost(usage: list[dict]) -> float:
    s = lambda k: sum(u.get(k) or 0 for u in usage)  # noqa: E731
    return (s('input_tokens') * PRICE['in'] + s('output_tokens') * PRICE['out']
            + s('cache_read_input_tokens') * PRICE['cache_read']
            + s('cache_creation_input_tokens') * PRICE['cache_write']) / 1_000_000


def main() -> None:
    ROOT = __import__('pathlib').Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    os.environ['LLM_PROVIDER'] = 'anthropic'
    os.environ['LLM_MODEL'] = 'claude-sonnet-5-5'
    os.environ.setdefault('LLM_EFFORT', 'medium')
    os.environ['TASKMATE_PROACTIVE_AUTO_ANALYZE'] = '0'      # không phân tích hàng loạt khi đồng bộ
    rules_wanted = {r.upper() for r in sys.argv[1:]} or None
    budget = float(os.getenv('TASKMATE_ACCEPT_BUDGET_USD') or 1.5)
    total_cost = 0.0
    os.environ.pop('GEMINI_API_KEY', None)
    from shared.config import PLANE_MCP_PIN, load_dotenv  # noqa: E402

    load_dotenv()
    os.environ.pop('PLANE_WRITE_TOKEN', None)
    os.environ.update(TASKMATE_UI_DATA_DIR=tempfile.mkdtemp(prefix='claude-proactive-'), TASKMATE_PLANE_MODE='live',
                      TASKMATE_WORKSPACE_MODE='1', TASKMATE_ROLE_SOURCE='plane', PLANE_API_HOST_URL='https://api.plane.so',
                      TASKMATE_CACHE_ENABLED='1', TASKMATE_SYNC_ENABLED='1', TASKMATE_PROACTIVE_ENABLED='1')
    os.environ.pop('TASKMATE_PLANE_PROJECT_IDS', None)
    os.environ.setdefault('PLANE_MCP_SERVER_VERSION', PLANE_MCP_PIN)
    from ui.agent_backend import AgentBackend  # noqa: E402

    b = AgentBackend.from_env()
    try:
        assert b.wiring_info().get('llm', '').startswith('Anthropic'), b.wiring_info().get('llm')
        b.v3.proactive_worker.stop()                 # không phân tích hàng loạt: chỉ chạy tay từng cảnh báo bên dưới
        t0 = time.monotonic()
        while time.monotonic() - t0 < 120:
            pids = b.v3.sync_service.project_ids()
            if pids and all(b.v3.sync_store.snapshot_info(b.v3.workspace, p) for p in pids):
                break
            time.sleep(2)
        alerts = [b.v3.alerts.get(r['alert_id']) for r in b.v3.alerts.list_alerts(b.v3.workspace, pids, 'x')]
        by_rule = {}
        for a in alerts:
            by_rule.setdefault(a['rule'], a)
        print('alerts by rule', Counter(a['rule'] for a in alerts), '| chọn:', sorted(by_rule))
        store = b.runtime.trace_store
        for rule in sorted(by_rule):
            if rules_wanted and rule not in rules_wanted:
                continue
            if total_cost >= budget:
                print(f'!! Dừng: chi phí ước tính {total_cost:.3f} USD đã chạm ngân sách {budget} USD')
                break
            a = by_rule[rule]
            t = time.monotonic()
            snap = b.v3.proactive._snapshot(a['project_id'])
            a = b.v3.proactive._with_related(a, snap[1] if snap else None)   # B2: ngữ cảnh tổng hợp như job nền
            print(f"  (ngữ cảnh: {len(a.get('related') or [])} cảnh báo liên quan)")
            res = b.v3.proactive.analyzer(a)
            dt = time.monotonic() - t
            ev = store.events_by_trace(res.get('trace_id')) if res.get('trace_id') else []
            steps = [(e.payload.get('selected_tool'), e.payload.get('accepted'), e.payload.get('guard_reason'))
                     for e in ev if e.event_type.value == 'agent.step']
            usage = [e.payload for e in ev if e.event_type.value == 'agent.llm.usage']
            print(f'\n=== {rule} {a["title"][:70]!r}  {dt:.1f}s')
            print('  tools/steps:', [s[0] for s in steps if s[0] not in ('proactive.grounding',)])
            vetoes = [s for s in steps if s[1] is False]
            if vetoes:
                print('  vetoes:', vetoes)
            cost = estimate_cost(usage)
            total_cost += cost
            print(f"  llm calls={len(usage)} in={sum(u.get('input_tokens') or 0 for u in usage)} "
                  f"cache_read={sum(u.get('cache_read_input_tokens') or 0 for u in usage)} "
                  f"cache_write={sum(u.get('cache_creation_input_tokens') or 0 for u in usage)} "
                  f"out={sum(u.get('output_tokens') or 0 for u in usage)} | ~{cost:.4f} USD (tổng {total_cost:.3f})")
            print('  status:', res.get('status'), '| conclusion:', res.get('conclusion'), '| stop:', res.get('stop_reason'),
                  '| grounding_errors:', res.get('grounding_errors'))
            claim = res.get('claim') or {}
            if claim.get('situation'):
                print('  situation:', claim['situation'][:300])
            for i, o in enumerate(claim.get('options') or []):
                print(f"  option {i}{'*' if i == claim.get('recommended_option') else ''}: {o['title'][:90]} | "
                      f"steps={len(o['steps'])} refs={len(o['evidence_refs'])} members={len(o['member_ids'])}")
            if claim.get('candidates'):
                print('  F03 candidates:', [(c['display_name'], c['rank'], c['fit_level']) for c in claim['candidates']])
            if claim.get('reason'):
                print('  abstain reason:', claim.get('reason'), claim.get('requested_conclusion'))
    finally:
        b.close()


if __name__ == '__main__':
    main()
