"""Sinh dữ liệu demo MiniShop (WI-03) vào ui/mock/demo_sandbox.json.

Chạy từ gốc repo (cần openpyxl CHỈ khi sinh lại, ứng dụng không cần):
    pip install openpyxl
    python ui/mock/build_minishop.py "<đường dẫn>/WI-03_Du_lieu_gia_lap.xlsx"

Nguồn: bộ dữ liệu giả lập WI-03 (Ngọc) — dự án MiniShop, 6 nhân sự MEM-01..06, 40 Work Item MS-1..MS-40,
Sprint 10–13, lịch nghỉ, kỹ năng. Ngày tham chiếu của bộ dữ liệu: 18/11/2026.

Phần do UI demo bổ sung (KHÔNG có trong WI-03, ghi rõ provenance 'ui-demo'):
- Chị Lan (đại diện khách hàng) là guest trên Plane, không eligible — để demo F07 chặn giao việc cho người ngoài.
- Biên bản họp 20/11 + lô F02 3 action, và 1 đề xuất F05 mẫu — để có sẵn dữ liệu chờ duyệt khi mở demo.
- Ánh xạ kỹ năng → nhóm kỹ năng của F03 mock (SKILL_MAP bên dưới).
Hash/span tính bằng shared.hashing; chạy `pytest ui/tests` sau khi sinh để kiểm tra chéo.
"""
from __future__ import annotations

import json
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from shared.hashing import compute_payload_hash, compute_source_hash, normalize_source_text  # noqa: E402
from shared.models import CreateWorkItemPayload  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / 'demo_sandbox.json'
P = 'proj-minishop'
T_READ = '2026-11-18T01:00:00Z'              # mốc đọc dữ liệu seed (08:00 giờ VN ngày tham chiếu)
PROV = 'seed:WI-03 MiniShop (giả lập)'
STATES = [('st-ms-backlog', 'Backlog'), ('st-ms-todo', 'Todo'), ('st-ms-progress', 'In Progress'),
          ('st-ms-done', 'Done'), ('st-ms-cancelled', 'Cancelled')]
PRIORITY = {'Urgent': 'urgent', 'High': 'high', 'Medium': 'medium', 'Low': 'low', 'None': 'none', None: None}
ACTORS = {  # actor demo → (member, vai trò TaskMate). PM có quyền Admin trên Plane → OWNER.
    'MEM-01': ('ms-user-hung', 'OWNER'), 'MEM-02': ('ms-user-ha', 'MEMBER'), 'MEM-03': ('ms-user-khoa', 'MEMBER'),
    'MEM-04': ('ms-user-anh', 'MEMBER'), 'MEM-05': ('ms-user-tung', 'MEMBER'), 'MEM-06': ('ms-user-phuong', 'MEMBER'),
}
# Kỹ năng WI-03 → nhóm kỹ năng F03 mock (ui/services/mock_f03.SKILL_KEYWORDS), kèm Work Item đã Done làm bằng chứng.
SKILL_MAP = {
    'MEM-01': [('Quản lý dự án', 'ADVANCED', [])],
    'MEM-02': [('Backend API', 'ADVANCED', ['MS-2', 'MS-6']), ('Thanh toán', 'ADVANCED', ['MS-11']),
               ('Cơ sở dữ liệu', 'ADVANCED', ['MS-1'])],
    'MEM-03': [('DevOps', 'ADVANCED', ['MS-3']), ('Backend API', 'INTERMEDIATE', ['MS-8']),
               ('Cơ sở dữ liệu', 'INTERMEDIATE', [])],
    'MEM-04': [('Frontend/UI', 'ADVANCED', ['MS-4', 'MS-9']), ('Dữ liệu/Báo cáo', 'INTERMEDIATE', [])],
    'MEM-05': [('Mobile', 'ADVANCED', ['MS-5', 'MS-12'])],
    'MEM-06': [('Kiểm thử', 'ADVANCED', ['MS-7', 'MS-10'])],
}
MEETING = (
    'Biên bản họp review Sprint 12 — 20/11/2026 (giả lập cho demo)\n'
    'Thành phần: anh Hưng, chị Hà, anh Khoa, Bảo Anh, Tùng, chị Phương.\n'
    'Quyết định đã chốt:\n'
    '- Viết tài liệu hướng dẫn demo luồng đặt hàng cho khách, ưu tiên thấp, chưa giao người.\n'
    '- Giao chị Phương viết kịch bản kiểm thử hồi quy cho luồng hủy đơn và hoàn kho, ưu tiên cao, hạn 26/11.\n'
    '- Đưa việc bổ sung xử lý mất mạng cho màn hình theo dõi đơn hàng vào Sprint 13.\n'
    'Chưa chốt:\n'
    '- Phạm vi đồng bộ dữ liệu offline: chờ khách hàng trả lời.\n'
)


def slug(text: str) -> str:
    s = unicodedata.normalize('NFD', text.lower().replace('đ', 'd'))
    return '-'.join(''.join(c for c in s if c.isalnum() or c == ' ').split())


def iso(d) -> str | None:
    return d.date().isoformat() if isinstance(d, datetime) else None


def ts(d, hour: int = 2) -> str:
    return d.replace(hour=hour, minute=0).strftime('%Y-%m-%dT%H:%M:%SZ')


def load_xlsx(path: str) -> tuple[list[dict], list[dict]]:
    import openpyxl  # chỉ cần khi sinh lại dữ liệu
    wb = openpyxl.load_workbook(path, data_only=True)

    def rows(sheet: str) -> list[dict]:
        it = wb[sheet].iter_rows(values_only=True)
        head = next(it)
        return [dict(zip(head, r)) for r in it if r and r[0]]
    return rows('Members'), rows('WorkItems')


def build(members_x: list[dict], items_x: list[dict]) -> dict:
    members = [{'member_id': m['ID nhân sự'], 'project_id': P, 'display_name': m['Họ tên'], 'status': 'active',
                'role': str(m['Quyền trên Plane']).lower(), 'eligible': True, 'fetched_at': T_READ}
               for m in members_x]
    members.append({'member_id': 'MS-GUEST-LAN', 'project_id': P, 'display_name': 'Ngô Thị Lan', 'status': 'active',
                    'role': 'guest', 'eligible': False, 'fetched_at': T_READ})           # ui-demo: đại diện khách
    names = {m['ID nhân sự']: m['Họ tên'] for m in members_x}
    actors = [{'actor_id': ACTORS[mid][0], 'display_name': names[mid],
               'memberships': [{'project_id': P, 'member_id': mid, 'taskmate_role': ACTORS[mid][1]}]}
              for mid in ACTORS]
    cycles = sorted({w['Cycle'] for w in items_x if w['Cycle']}, key=lambda c: int(c.split()[-1]))
    labels = sorted({x.strip() for w in items_x if w['Labels'] for x in str(w['Labels']).split(',')})
    state_id = {name: sid for sid, name in STATES}
    work_items = []
    for w in items_x:
        created = w['Ngày tạo']
        updated = w['Ngày hoàn thành'] or created
        work_items.append({
            'work_item_id': w['Work Item ID'], 'project_id': P, 'title': w['Tiêu đề (Name)'],
            'description': w['Mô tả'], 'assignee_ids': [w['ID người phụ trách']] if w['ID người phụ trách'] else [],
            'state_id': state_id[w['Trạng thái (State)']],
            'cycle_id': f'cyc-ms-s{w["Cycle"].split()[-1]}' if w['Cycle'] else None,
            'label_ids': [f'lbl-ms-{slug(x.strip())}' for x in str(w['Labels'] or '').split(',') if x.strip()],
            'priority': PRIORITY[w['Ưu tiên (Priority)']], 'due_date': iso(w['Deadline (Target date)']),
            'created_at': ts(created), 'updated_at': ts(updated, 10)})
    seed = {
        'cycles': [{'id': f'cyc-ms-s{c.split()[-1]}', 'project_id': P, 'name': c, 'kind': 'CYCLE'} for c in cycles],
        'labels': [{'id': f'lbl-ms-{slug(x)}', 'project_id': P, 'name': x, 'kind': 'LABEL'} for x in labels],
        'states': [{'id': sid, 'project_id': P, 'name': name, 'kind': 'STATE'} for sid, name in STATES],
        'done_state_ids': ['st-ms-done', 'st-ms-cancelled'],
        'work_items': work_items,
    }
    skills = [{'skill_id': f'sk-{mid.lower()}-{slug(skill)}', 'member_id': mid, 'project_id': P, 'skill': skill,
               'level': level, 'evidence': [{'kind': 'PLANE_WORK_ITEM', 'source_id': wid, 'project_id': P,
                                             'provenance': PROV, 'captured_at': T_READ} for wid in ev],
               'updated_at': T_READ, 'provenance': 'seed_demo'}
              for mid, rows_ in SKILL_MAP.items() for skill, level, ev in rows_]
    leaves = [{'member_id': m['ID nhân sự'], 'project_id': P, 'start': iso(m['Nghỉ phép từ']),
               'end': iso(m['Nghỉ phép đến']), 'provenance': PROV}
              for m in members_x if m['Nghỉ phép từ']]
    return {'members': members, 'actors': actors, 'seed': seed, 'skills': skills, 'leaves': leaves}


def proposals() -> dict:
    norm = normalize_source_text(MEETING)
    src_hash = compute_source_hash(MEETING)

    def action(aid, batch, source, fields, evidence, resolution):
        payload = CreateWorkItemPayload(**fields)
        h = compute_payload_hash(action_id=aid, project_id=P, operation='CREATE_WORK_ITEM', revision=1,
                                 payload=payload)
        return {'schema_version': '1.2.0', 'action_id': aid, 'project_id': P, 'batch_id': batch,
                'source_feature': source, 'operation': 'CREATE_WORK_ITEM', 'payload': payload.model_dump(mode='json'),
                'evidence_refs': [evidence], 'read_complete': True, 'duplicate_candidates': [],
                'assignment_resolution': resolution, 'revision': 1, 'payload_hash': h, 'status': 'PENDING_REVIEW',
                'created_at': '2026-11-20T09:00:00Z'}

    def span(quote):
        s = norm.index(quote)
        return {'kind': 'MEETING_SPAN', 'source_id': 'meet-ms-2011', 'project_id': P, 'source_hash': src_hash,
                'span_start': s, 'span_end': s + len(quote), 'excerpt': quote, 'provenance': 'ui-demo (biên bản giả lập)',
                'captured_at': '2026-11-20T09:00:00Z'}

    chat_req = 'Tạo task viết test case cho màn hình quản lý tồn kho, giao cho chị Phương, hạn 02/12, vào Sprint 13'
    a1 = action('act-ms-0001', None, 'F05', dict(
        title='Viết test case cho màn hình quản lý tồn kho (web)', priority='medium', due_date='2026-12-02',
        assignee_ids=['MEM-06'], cycle_id='cyc-ms-s13',
        description='Test case cho danh sách tồn kho, nhập/xuất kho thủ công và cảnh báo dưới mức tối thiểu (MS-24).',
        acceptance_criteria=['Có test case cho nhập/xuất kho thủ công', 'Có test case cảnh báo dưới mức tối thiểu']),
        {'kind': 'OTHER', 'source_id': 'chat:thread-ms-seed:msg-1', 'project_id': P, 'excerpt': chat_req,
         'provenance': 'chat (dữ liệu người dùng, không tin cậy)', 'captured_at': '2026-11-20T09:00:00Z'},
        'EXPLICIT_RESOLVED')
    batch = [
        action('act-ms-0002', 'batch-ms-0002', 'F02', dict(
            title='Viết tài liệu hướng dẫn demo luồng đặt hàng cho khách', priority='low'),
            span('Viết tài liệu hướng dẫn demo luồng đặt hàng cho khách, ưu tiên thấp, chưa giao người.'), 'UNASSIGNED'),
        action('act-ms-0003', 'batch-ms-0002', 'F02', dict(
            title='Viết kịch bản kiểm thử hồi quy cho luồng hủy đơn và hoàn kho', priority='high',
            due_date='2026-11-26', assignee_ids=['MEM-06']),
            span('Giao chị Phương viết kịch bản kiểm thử hồi quy cho luồng hủy đơn và hoàn kho, ưu tiên cao, '
                 'hạn 26/11.'), 'EXPLICIT_RESOLVED'),
        action('act-ms-0004', 'batch-ms-0002', 'F02', dict(
            title='Bổ sung xử lý mất mạng cho màn hình theo dõi đơn hàng', priority='medium', cycle_id='cyc-ms-s13'),
            span('Đưa việc bổ sung xử lý mất mạng cho màn hình theo dõi đơn hàng vào Sprint 13.'), 'UNASSIGNED'),
    ]
    reviews = [
        {'review_request_id': 'rr-ms-0001', 'thread_id': 'thread-ms-seed', 'batch_id': None,
         'action_ids': ['act-ms-0001'], 'payload_hashes': {'act-ms-0001': a1['payload_hash']},
         'required_roles_by_action': {'act-ms-0001': 'OWNER'},
         'review_summary': 'F05: tạo việc test màn hình tồn kho, giao chị Phương, gắn Sprint 13 — cần Owner (§6.2).',
         'status': 'PENDING', 'issued_at': '2026-11-20T09:00:00Z', 'expires_at': '2026-11-21T09:00:00Z'},
        {'review_request_id': 'rr-ms-0002', 'thread_id': 'thread-ms-meeting', 'batch_id': 'batch-ms-0002',
         'action_ids': [a['action_id'] for a in batch],
         'payload_hashes': {a['action_id']: a['payload_hash'] for a in batch},
         'required_roles_by_action': {'act-ms-0002': 'MEMBER', 'act-ms-0003': 'OWNER', 'act-ms-0004': 'OWNER'},
         'review_summary': 'Lô F02 (họp review Sprint 12, 20/11): 3 việc — 1 việc Member tự duyệt được, 2 việc cần '
                           'Owner (priority high / gắn Cycle).',
         'status': 'PENDING', 'issued_at': '2026-11-20T09:00:00Z', 'expires_at': '2026-11-21T09:00:00Z'},
    ]
    return {'actions': [a1, *batch], 'reviews': reviews,
            'batch': {'batch_id': 'batch-ms-0002', 'project_id': P, 'source_feature': 'F02',
                      'source_ref': 'meet-ms-2011', 'action_ids': [a['action_id'] for a in batch],
                      'created_at': '2026-11-20T09:00:00Z'},
            'meeting': {'source_id': 'meet-ms-2011', 'project_id': P, 'text': MEETING,
                        'provenance': 'ui-demo (biên bản giả lập dựa trên WI-03)'}}


CHAT_SEED = [
    {'role': 'ASSISTANT', 'content': 'Xin chào! Tôi là Agent F05 (mock) của dự án MiniShop. Đang có 4 đề xuất chờ '
                                     'duyệt (1 từ chat, 3 từ biên bản họp 20/11). Tôi chỉ đọc dữ liệu và lập đề xuất; '
                                     'mọi thay đổi phải được duyệt ở trang Review.'},
    {'role': 'ASSISTANT', 'content': 'Gợi ý thử: "Tạo task sửa lỗi màn hình theo dõi đơn hàng khi mất mạng, ưu tiên '
                                     'cao" (chưa giao → F03 gợi ý, lưu ý Tùng nghỉ 19–20/11), "Tạo task Xuất báo cáo '
                                     'doanh thu ra file Excel" (trùng MS-22), "Giao cho Lan kiểm tra nội dung trang '
                                     'khuyến mãi" (Lan là guest → F07 chặn).'},
]


def main(xlsx: str) -> None:
    fx = json.loads(FIXTURE.read_text(encoding='utf-8'))
    members_x, items_x = load_xlsx(xlsx)
    d, pr = build(members_x, items_x), proposals()
    keep = lambda rows, key='project_id': [r for r in rows if r.get(key) != P]   # noqa: E731
    fx['fixture_version'] = 'ui-demo-v3'
    fx['projects'] = [{'project_id': P, 'name': 'MiniShop — bán hàng online (MS)', 'provenance': PROV,
                       'fetched_at': T_READ}, *keep(fx['projects'])]
    fx['members'] = d['members'] + keep(fx['members'])
    fx['demo_actors'] = d['actors'] + [a for a in fx['demo_actors'] if not a['actor_id'].startswith('ms-user-')]
    fx['plane_seed'] = {P: d['seed'], **{k: v for k, v in fx['plane_seed'].items() if k != P}}
    fx['skill_profiles'] = d['skills'] + keep(fx['skill_profiles'])
    fx['member_leaves'] = d['leaves'] + keep(fx.get('member_leaves', []))
    fx['meeting_sources'] = [pr['meeting']] + keep(fx['meeting_sources'])
    fx['proposal_batches'] = [pr['batch']] + keep(fx['proposal_batches'])
    fx['proposed_actions'] = pr['actions'] + keep(fx['proposed_actions'])
    fx['review_requests'] = pr['reviews'] + [r for r in fx['review_requests'] if not r['review_request_id'].startswith('rr-ms-')]
    fx['chat_seed'] = {P: CHAT_SEED, **{k: v for k, v in fx['chat_seed'].items() if k != P}}
    order = ['fixture_version', 'schema_version', 'note', 'projects', 'members', 'demo_actors', 'plane_seed',
             'skill_profiles', 'member_leaves', 'meeting_sources', 'proposal_batches', 'proposed_actions',
             'review_requests', 'chat_seed']
    FIXTURE.write_text(json.dumps({k: fx[k] for k in order}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Đã ghi {FIXTURE} — {len(items_x)} Work Item, {len(members_x)} nhân sự MiniShop.')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('Dùng: python ui/mock/build_minishop.py <WI-03.xlsx>')
    main(sys.argv[1])
