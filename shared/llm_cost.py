"""Chi phí ƯỚC TÍNH của một lời gọi LLM theo bảng giá công bố (USD / 1 triệu token) — KHÔNG phải số đã thanh toán.

Dùng cho telemetry (trace, kho cảnh báo, giới hạn chi phí phân tích tự động). Model không có trong bảng → None (không
đoán). input_tokens của Claude KHÔNG gồm phần đọc/ghi cache; output_tokens GỒM thinking.
"""
from __future__ import annotations

from typing import Any

# Claude Sonnet 5.5 — bảng giá Anthropic: input 2, output 10, cache read 0.10, cache write (TTL 5 phút) 2.50.
PRICES_USD_PER_MTOK: dict[str, dict[str, float]] = {
    'claude-sonnet-5-5': {'input': 2.0, 'output': 10.0, 'cache_read': 0.10, 'cache_write': 2.50},
}


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def estimate_usd(model: str | None, usage: dict[str, Any] | None) -> float | None:
    price = PRICES_USD_PER_MTOK.get(str(model or ''))
    if price is None or not isinstance(usage, dict) or any(
            type(usage.get(k)) is not int or usage[k] < 0 for k in ('input_tokens', 'output_tokens')):
        return None
    total = (_int(usage.get('input_tokens')) * price['input'] + _int(usage.get('output_tokens')) * price['output']
             + _int(usage.get('cache_read_input_tokens')) * price['cache_read']
             + _int(usage.get('cache_creation_input_tokens')) * price['cache_write'])
    return round(total / 1_000_000, 6)


def summarize_run(events: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Tóm tắt MỘT run từ các event trace (event_type, payload): số lời gọi LLM, token (gồm cache), effort, thời gian
    LLM / đọc Plane / F03 / F07 và chi phí ƯỚC TÍNH. cost_complete=False khi thiếu telemetry để định giá (vd. F03 không
    báo input token, model không có trong bảng giá) — khi đó est_cost_total_usd chỉ là PHẦN đã định giá được."""
    out: dict[str, Any] = {'llm_calls': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read_input_tokens': 0,
                           'cache_creation_input_tokens': 0, 'efforts': [], 'llm_est_usd': 0.0, 'llm_ms': 0,
                           'router_calls': 0, 'router_ms': 0, 'f03_llm_calls': 0, 'f03_llm_ms': 0,
                           'f03_tokens': {}, 'router_tokens': {}, 'router_est_usd': 0.0, 'f03_calls': 0, 'f03_est_usd': 0.0, 'f03_ms': 0, 'plane_ms': 0, 'plane_reads': 0,
                           'f07_ms': 0, 'f07_checks': 0, 'cost_complete': True}
    for etype, p in events:
        if etype == 'agent.llm.usage':
            out['llm_calls'] += p.get('attempts', 1)
            if p.get('purpose') == 'route':
                out['router_calls'] += p.get('attempts', 1)
                out['router_ms'] += _int(p.get('latency_ms'))
                out['router_est_usd'] += p.get('est_cost_usd') or 0.0
                for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
                    out['router_tokens'][k] = out['router_tokens'].get(k, 0) + _int(p.get(k))
            if p.get('cost_complete') is False:
                out['cost_complete'] = False
            for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
                out[k] += _int(p.get(k))
            out['llm_ms'] += _int(p.get('latency_ms'))
            if p.get('effort') and p['effort'] not in out['efforts']:
                out['efforts'].append(p['effort'])
            est = p.get('est_cost_usd')
            est = est if isinstance(est, (int, float)) else estimate_usd(p.get('model'), p)
            if est is None:
                out['cost_complete'] = False
            else:
                out['llm_est_usd'] += est
        elif etype == 'agent.tool.result':
            if p.get('tool_contract') == 'recommend_assignees':
                out['f03_calls'] += 1
                out['f03_ms'] += _int(p.get('latency_ms'))
                diag = p.get('f03_diagnostic') or {}
                for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
                    calls = diag.get('api_calls') or []
                    n = sum(_int(c.get(k)) for c in calls) if calls else _int(diag.get(k))
                    out['f03_tokens'][k] = out['f03_tokens'].get(k, 0) + n
                    out[k] += n
                out['f03_llm_calls'] += _int(diag.get('llm_calls'))
                out['f03_llm_ms'] += _int(diag.get('llm_ms'))
                if diag.get('cost_complete') is False:
                    out['cost_complete'] = False
                est = diag.get('est_cost_usd')
                if isinstance(est, (int, float)):
                    out['f03_est_usd'] += est
                elif diag.get('ranker') != 'mock' and diag.get('llm_calls') != 0:
                    out['cost_complete'] = False     # ranker đã/có thể đã gọi nhưng không báo đủ token để định giá
            else:
                out['plane_reads'] += 1
                out['plane_ms'] += _int(p.get('latency_ms'))
        elif etype == 'f07.validation':
            out['f07_checks'] += 1
            out['f07_ms'] += _int(p.get('duration_ms'))
    out['llm_est_usd'] = round(out['llm_est_usd'], 6)
    out['f03_est_usd'] = round(out['f03_est_usd'], 6)
    out['est_cost_total_usd'] = round(out['llm_est_usd'] + out['f03_est_usd'], 6)
    return out


__all__ = ['PRICES_USD_PER_MTOK', 'estimate_usd', 'summarize_run']
