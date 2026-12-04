"""Nghiệm thu Agent chat (B1) bằng Claude Sonnet 5.5 — KHÔNG ghi Plane (dừng ở đề xuất chờ duyệt, không phê duyệt):

    python scripts/acceptance_reactive_claude.py --member <member_id> --project <project_id> ["câu yêu cầu"]

Mặc định câu yêu cầu là kịch bản Cycle có nguy cơ trễ. In: các bước/công cụ Agent chọn, lần bị guard phủ quyết, token
(gồm cache), chi phí ước tính, kết quả (đề xuất CREATE/UPDATE/ASSIGN chờ duyệt hoặc câu trả lời)."""
import argparse
import os
import sys
import tempfile
import time

DEFAULT_ASK = ('Cycle hiện tại có nguy cơ trễ tiến độ. Hãy kiểm tra các công việc trong Cycle, xác định việc gây rủi ro '
               'và lập đề xuất xử lý phù hợp (phân công lại, điều chỉnh hạn hoặc ưu tiên nếu cần).')


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--member', required=True)
    ap.add_argument('--project', required=True)
    ap.add_argument('ask', nargs='?', default=DEFAULT_ASK)
    args = ap.parse_args()
    ROOT = __import__('pathlib').Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    os.environ['LLM_PROVIDER'] = 'anthropic'
    os.environ['LLM_MODEL'] = 'claude-sonnet-5-5'
    os.environ.setdefault('LLM_EFFORT', 'medium')
    os.environ.pop('GEMINI_API_KEY', None)
    from shared.config import PLANE_MCP_PIN, load_dotenv  # noqa: E402

    load_dotenv()
    os.environ.pop('PLANE_WRITE_TOKEN', None)              # không có quyền ghi: F08 không thể chạy
    os.environ.update(TASKMATE_UI_DATA_DIR=tempfile.mkdtemp(prefix='claude-reactive-'), TASKMATE_PLANE_MODE='live',
                      TASKMATE_WORKSPACE_MODE='1', TASKMATE_ROLE_SOURCE='plane', PLANE_API_HOST_URL='https://api.plane.so',
                      TASKMATE_PROACTIVE_ENABLED='0', TASKMATE_SYNC_ENABLED='0', TASKMATE_CACHE_ENABLED='0')
    os.environ.setdefault('PLANE_MCP_SERVER_VERSION', PLANE_MCP_PIN)
    from scripts.acceptance_proactive_claude import estimate_cost  # noqa: E402
    from ui.agent_backend import AgentBackend  # noqa: E402

    b = AgentBackend.from_env()
    try:
        assert b.wiring_info().get('llm', '').startswith('Anthropic'), b.wiring_info().get('llm')
        token = b.select_project(b.login_member(args.member), args.project)
        t = time.monotonic()
        b.send_chat(token, args.ask)
        dt = time.monotonic() - t
        _, _, ui = b._ctx(token)
        st = b._state(ui.current_thread)
        ev = b.runtime.trace_store.events_by_trace(st.trace_id) if st and st.trace_id else []
        steps = [(e.payload.get('selected_tool'), e.payload.get('accepted'), e.payload.get('guard_reason'))
                 for e in ev if e.event_type.value == 'agent.step']
        usage = [e.payload for e in ev if e.event_type.value == 'agent.llm.usage']
        print(f'=== {dt:.1f}s | stop={st.stop_reason.value if st and st.stop_reason else None} '
              f'| wait={st.wait_state.value if st and st.wait_state else None}')
        print('  steps:', [s[0] for s in steps])
        for s in steps:
            if s[1] is False:
                print('  veto:', s[0], (s[2] or '')[:160])
        print(f"  llm calls={len(usage)} in={sum(u.get('input_tokens') or 0 for u in usage)} "
              f"cache_read={sum(u.get('cache_read_input_tokens') or 0 for u in usage)} "
              f"out={sum(u.get('output_tokens') or 0 for u in usage)} | ~{estimate_cost(usage):.4f} USD")
        for g in b.get_review_view(token).groups:
            if g.review.status == 'PENDING':
                for v in g.actions:
                    a = v.action
                    print('  PROPOSAL', a.operation.value, a.payload.model_dump(mode='json', exclude_none=True),
                          '| resolution', a.assignment_resolution.value if a.assignment_resolution else None,
                          '| rationale', (a.evidence_refs[0].excerpt if a.evidence_refs else '')[:160])
        if st and st.answer_text:
            print('  answer:', st.answer_text[:600])
        print('  (Không phê duyệt, không ghi Plane.)')
    finally:
        b.close()


if __name__ == '__main__':
    main()
