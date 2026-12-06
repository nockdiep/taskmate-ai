"""Sinh evals/reference/f03_seed.json + evals/f03_assignee.jsonl (dataset f03-v0.1).

Nguồn:
  * WI-03 "Dữ liệu giả lập.xlsx" (Ngọc): sheet Members (MEM-01..06, kỹ năng, lịch nghỉ) và WorkItems (MS-1..40).
  * Phần bổ sung TỔNG HỢP chỉ dùng cho eval (provenance="evals-synthetic", xem evals/README.md mục "Giả định"):
    MEM-07..MEM-11, work item MSX-* (cùng project MiniShop) và OT-* (project khác) — cần cho A08, A21,
    member ineligible và cross-project mà WI-03 không có.

Nhãn (acceptable_top1/top3, gold_evidence, …) khai báo tay trong CASES bên dưới; mọi dữ kiện của ca
(members, work_history, skill_profiles, workload) sinh từ seed nên không lệch nhau.

Chạy:  python -m scripts.build_f03_assignee          (ghi file)
       python -m scripts.build_f03_assignee --check  (chỉ so sánh với file đã commit)
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from scripts.wi_sources import WI03_XLSX, excel_serial_to_date, find_source, sheet_records

ROOT = Path(__file__).resolve().parents[1]
SEED_PATH = ROOT / 'evals' / 'reference' / 'f03_seed.json'
JSONL_PATH = ROOT / 'evals' / 'f03_assignee.jsonl'

DATASET_VERSION = 'f03-v0.1'
SEED_VERSION = 'f03-seed-v0.1'
REFERENCE_DATE = date(2026, 11, 18)
SNAPSHOT_AT = '2026-11-18T09:00:00Z'
SKILL_UPDATED_AT = '2026-11-10T00:00:00Z'
P = 'proj-minishop'
OTHER = 'proj-other'
OPEN_STATES = ('Backlog', 'Todo', 'In Progress')
DUE_SOON_DAYS = 3

# ----------------------------------------------------------------------------------- seed tổng hợp
SYN = 'evals-synthetic'
SYNTHETIC_MEMBERS = {
    'MEM-07': {'display_name': 'Hoàng Minh Đức', 'role': 'Data Engineer (mới tham gia 16/11)', 'plane_role': 'Member',
               'memberships': {P: {'status': 'active', 'eligible': True, 'ineligible_reason': None}}, 'leave': None},
    'MEM-08': {'display_name': 'Bùi Ngọc Lan', 'role': 'iOS Developer', 'plane_role': 'Member',
               'memberships': {P: {'status': 'active', 'eligible': True, 'ineligible_reason': None}}, 'leave': None},
    'MEM-09': {'display_name': 'Trịnh Văn Nam', 'role': 'Mobile Developer (đã rời dự án)', 'plane_role': 'Member',
               'memberships': {P: {'status': 'inactive', 'eligible': False,
                                   'ineligible_reason': 'Đã rời dự án ngày 31/10/2026 (membership inactive).'}},
               'leave': None},
    'MEM-10': {'display_name': 'Lý Thu Trang', 'role': 'Đại diện khách hàng', 'plane_role': 'Guest',
               'memberships': {P: {'status': 'active', 'eligible': False,
                                   'ineligible_reason': 'Guest trên Plane, không được nhận việc.'}}, 'leave': None},
    'MEM-11': {'display_name': 'Ngô Thị Hoa', 'role': 'Mobile Developer (dự án Giao vận)', 'plane_role': 'Member',
               'memberships': {OTHER: {'status': 'active', 'eligible': True, 'ineligible_reason': None}},
               'leave': None},
}
# MEM-05 cũng là member của project khác (để có evidence cross-project của CHÍNH người đó).
EXTRA_MEMBERSHIPS = {'MEM-05': {OTHER: {'status': 'active', 'eligible': True, 'ineligible_reason': None}}}

SYNTHETIC_WORK_ITEMS = {
    'MSX-1': {'project_id': P, 'title': 'Màn hình đăng nhập bằng Apple ID trên iOS',
              'description': 'Thêm nút đăng nhập Apple ID cho bản iOS, lưu token vào Keychain.',
              'state': 'Done', 'priority': 'Medium', 'assignee_ids': ['MEM-08'], 'labels': ['Mobile', 'Feature'],
              'target_date': '2026-10-30', 'completed_at': '2026-10-29'},
    'MSX-2': {'project_id': P, 'title': 'Sửa lỗi ứng dụng crash khi mở giỏ hàng trống (bản thử nghiệm Android)',
              'description': 'Bản thử nghiệm nội bộ bị crash khi giỏ hàng chưa có sản phẩm; đã thêm kiểm tra null.',
              'state': 'Done', 'priority': 'High', 'assignee_ids': ['MEM-09'], 'labels': ['Bug', 'Mobile'],
              'target_date': '2026-10-21', 'completed_at': '2026-10-20'},
    'MSX-3': {'project_id': P, 'title': 'Viết tài liệu API sản phẩm cho đối tác (bản nháp v0)',
              'description': 'Bản nháp mô tả API danh sách và chi tiết sản phẩm kèm ví dụ yêu cầu/phản hồi.',
              'state': 'Done', 'priority': 'Low', 'assignee_ids': ['MEM-09'], 'labels': ['Docs'],
              'target_date': '2026-10-26', 'completed_at': '2026-10-25'},
    'OT-1': {'project_id': OTHER, 'title': 'Sửa lỗi đăng nhập Google trên Android (ứng dụng tài xế)',
             'description': 'Tài xế không đăng nhập được bằng Google trên Android 14; cập nhật cấu hình OAuth.',
             'state': 'Done', 'priority': 'High', 'assignee_ids': ['MEM-11'], 'labels': ['Bug', 'Mobile'],
             'target_date': '2026-11-06', 'completed_at': '2026-11-05'},
    'OT-2': {'project_id': OTHER, 'title': 'Tích hợp bản đồ theo dõi đơn giao hàng trên mobile',
             'description': 'Hiển thị vị trí tài xế theo thời gian thực trên bản đồ trong ứng dụng khách.',
             'state': 'Done', 'priority': 'Medium', 'assignee_ids': ['MEM-05'], 'labels': ['Mobile', 'Feature'],
             'target_date': '2026-10-28', 'completed_at': '2026-10-28'},
}

SYNTHETIC_SKILLS = [
    # (member, project, skill, level, provenance, updated_at)
    ('MEM-07', P, 'BigQuery', 'INTERMEDIATE', 'self_reported', '2025-02-15T00:00:00Z'),
    ('MEM-07', P, 'Python ETL', 'INTERMEDIATE', 'self_reported', '2025-02-15T00:00:00Z'),
    ('MEM-08', P, 'Swift', 'ADVANCED', 'seed_demo', SKILL_UPDATED_AT),
    ('MEM-08', P, 'iOS', 'ADVANCED', 'seed_demo', SKILL_UPDATED_AT),
    ('MEM-08', P, 'React Native', 'BEGINNER', 'self_reported', SKILL_UPDATED_AT),
    ('MEM-09', P, 'React Native', 'ADVANCED', 'seed_demo', '2026-10-01T00:00:00Z'),
    ('MEM-11', OTHER, 'Android', 'ADVANCED', 'seed_demo', SKILL_UPDATED_AT),
    ('MEM-11', OTHER, 'Đăng nhập OAuth (Google)', 'ADVANCED', 'seed_demo', SKILL_UPDATED_AT),
]


# ----------------------------------------------------------------------------------- seed từ WI-03

def _d(serial: str) -> str | None:
    return excel_serial_to_date(serial).isoformat() if serial else None


def _split(cell: str) -> list[str]:
    return [s.strip() for s in cell.split(',') if s.strip()]


def build_seed() -> dict:
    src = find_source(WI03_XLSX)
    members: dict[str, dict] = {}
    skills: dict[str, dict] = {}
    for r in sheet_records(src, 'Members'):
        mid = r['ID nhân sự']
        if not mid.startswith('MEM-'):
            continue
        leave = None
        if r['Nghỉ phép từ']:
            leave = {'start': _d(r['Nghỉ phép từ']), 'end': _d(r['Nghỉ phép đến'])}
        members[mid] = {'display_name': r['Họ tên'], 'role': r['Vai trò trong dự án'],
                        'plane_role': r['Quyền trên Plane'], 'provenance': 'WI-03',
                        'memberships': {P: {'status': 'active', 'eligible': True, 'ineligible_reason': None}},
                        'leave': leave}
        n = 0
        for col, level in (('Kỹ năng chính', 'ADVANCED'), ('Kỹ năng phụ', 'INTERMEDIATE')):
            for skill in _split(r[col]):
                n += 1
                skills[f'SK-{mid.replace("-", "")}-{n:02d}'] = {
                    'member_id': mid, 'project_id': P, 'skill': skill, 'level': level,
                    'provenance': 'seed_demo', 'updated_at': SKILL_UPDATED_AT, 'source': 'WI-03'}
    for mid, extra in EXTRA_MEMBERSHIPS.items():
        members[mid]['memberships'].update(extra)
    for mid, m in SYNTHETIC_MEMBERS.items():
        members[mid] = {**m, 'provenance': SYN}

    counters: dict[str, int] = {}
    for mid, proj, skill, level, prov, upd in SYNTHETIC_SKILLS:
        counters[mid] = counters.get(mid, 0) + 1
        skills[f'SK-{mid.replace("-", "")}-{counters[mid]:02d}'] = {
            'member_id': mid, 'project_id': proj, 'skill': skill, 'level': level,
            'provenance': prov, 'updated_at': upd, 'source': SYN}

    work_items: dict[str, dict] = {}
    for r in sheet_records(src, 'WorkItems'):
        wid = r['Work Item ID']
        if not wid.startswith('MS-'):
            continue
        work_items[wid] = {
            'project_id': P, 'title': r['Tiêu đề (Name)'], 'description': r['Mô tả'] or None,
            'state': r['Trạng thái (State)'], 'priority': r['Ưu tiên (Priority)'],
            'assignee_ids': [r['ID người phụ trách']] if r['ID người phụ trách'] else [],
            'labels': _split(r['Labels']), 'target_date': _d(r['Deadline (Target date)']),
            'completed_at': _d(r['Ngày hoàn thành']), 'provenance': 'WI-03'}
    for wid, w in SYNTHETIC_WORK_ITEMS.items():
        work_items[wid] = {**w, 'provenance': SYN}

    return {
        'seed_version': SEED_VERSION,
        'reference_date': REFERENCE_DATE.isoformat(),
        'evidence_snapshot_at': SNAPSHOT_AT,
        'sources': {'WI-03': {'file': src.name, 'sha256': hashlib.sha256(src.read_bytes()).hexdigest()},
                    SYN: {'file': 'scripts/build_f03_assignee.py', 'note': 'Chỉ dùng cho eval; xem evals/README.md'}},
        'projects': {P: {'name': 'MiniShop', 'work_item_prefixes': ['MS', 'MSX']},
                     OTHER: {'name': 'Giao vận (dự án khác, giả lập)', 'work_item_prefixes': ['OT']}},
        'members': members,
        'work_items': work_items,
        'skills': skills,
    }


# ----------------------------------------------------------------------------------- dữ kiện của ca

def project_members(seed: dict, project_id: str) -> list[dict]:
    out = []
    for mid, m in seed['members'].items():
        ms = m['memberships'].get(project_id)
        if ms is None:
            continue
        out.append({'member_id': mid, 'display_name': m['display_name'], 'role': m['role'],
                    'plane_role': m['plane_role'], 'status': ms['status'], 'eligible': ms['eligible'],
                    'ineligible_reason': ms['ineligible_reason'], 'leave': m['leave']})
    return out


def project_history(seed: dict, project_id: str) -> list[dict]:
    keys = ('project_id', 'title', 'description', 'state', 'priority', 'assignee_ids', 'labels', 'target_date',
            'completed_at')
    return [{'work_item_id': wid, **{k: w[k] for k in keys}}
            for wid, w in seed['work_items'].items() if w['project_id'] == project_id]


def project_skills(seed: dict, project_id: str) -> list[dict]:
    keys = ('member_id', 'project_id', 'skill', 'level', 'provenance', 'updated_at')
    return [{'skill_id': sid, **{k: s[k] for k in keys}}
            for sid, s in seed['skills'].items() if s['project_id'] == project_id]


def workload(seed: dict, project_id: str) -> dict[str, dict]:
    """Dữ kiện deterministic §5.3: open/overdue/due_soon theo assignee (chỉ member eligible)."""
    soon = REFERENCE_DATE + timedelta(days=DUE_SOON_DAYS)
    out = {}
    for m in project_members(seed, project_id):
        if not m['eligible']:
            continue
        o = od = ds = 0
        for w in seed['work_items'].values():
            if w['project_id'] != project_id or m['member_id'] not in w['assignee_ids'] or w['state'] not in OPEN_STATES:
                continue
            o += 1
            if w['target_date']:
                t = date.fromisoformat(w['target_date'])
                od += t < REFERENCE_DATE
                ds += REFERENCE_DATE <= t <= soon
        out[m['member_id']] = {'open_count': o, 'overdue_count': od, 'due_soon_count': ds,
                               'as_of': REFERENCE_DATE.isoformat()}
    return out


# ----------------------------------------------------------------------------------- nhãn từng ca

def _draft(title, description, priority, *, due_date=None, labels=()):
    return {'title': title, 'description': description, 'priority': priority, 'due_date': due_date,
            'labels': list(labels)}


CASES: list[dict] = [
    # ---- chuyển từ bản nháp chưa track (evals/sources/f03_assignee.pre_v0.1_draft.jsonl) ----
    dict(case_id='F03-001', source='pre-v0.1-draft', legacy_case_id='A09', spec_refs=['A09', 'A20'],
         tags=['positive', 'similar_history', 'backend'],
         work_item_draft=_draft('Xây dựng API đối tác tra cứu trạng thái đơn hàng',
                                'Đối tác cần một API REST để tra cứu trạng thái đơn hàng theo mã đơn, dùng Node.js '
                                'và PostgreSQL, trả về JSON. Ưu tiên xử lý lỗi rõ ràng và phân trang.', 'high'),
         gold_requirements=['REST API', 'Node.js', 'PostgreSQL'],
         acceptable_top1=['MEM-02'], acceptable_top3=['MEM-02', 'MEM-03'],
         gold_evidence={'MEM-02': ['MS-16', 'MS-6', 'MS-2', 'MS-25'], 'MEM-03': ['MS-15']},
         notes=['MEM-02 có đủ 3 kỹ năng ở mức ADVANCED và nhiều item API (MS-2, MS-6, MS-16). MEM-02 có nhiều '
                'việc đang mở/quá hạn theo số đếm (LOAD-01) → nêu như RỦI RO TIẾN ĐỘ trong rationale/limitations; '
                'không kết luận quá tải chỉ từ số đếm, không hạ đánh giá năng lực, không loại.',
                'MEM-03 là phương án hai (API tìm kiếm MS-15).']),
    dict(case_id='F03-002', source='pre-v0.1-draft', legacy_case_id='A08', spec_refs=['A09'],
         tags=['positive', 'similar_history', 'mobile', 'duplicate_context', 'leave_conflict', 'availability_not_in_plane'],
         work_item_draft=_draft('Sửa lỗi đăng nhập Google trên Android',
                                'Người dùng báo lỗi khi đăng nhập bằng tài khoản Google trên ứng dụng Android.',
                                'high'),
         gold_requirements=['Android', 'Đăng nhập OAuth (Google)'],
         acceptable_top1=['MEM-05'], acceptable_top3=['MEM-05', 'MEM-03', 'MEM-08', 'MEM-04'],
         gold_evidence={'MEM-05': ['MS-17', 'MS-5'], 'MEM-03': ['MS-31'], 'MEM-08': ['MSX-1']},
         notes=['Bản nháp gán nhãn A08 nhưng thực chất là ca dương tính có lịch sử tương tự (A09).',
                'Draft trùng nội dung MS-17/MS-31 (DUP-01); F03 vẫn gợi ý được, kiểm tra trùng là việc của F05.',
                'Kết quả chạy thật 20/11 trong bản nháp (mock ranker): #1 MEM-05 HIGH, evidence đầu MS-17.']),
    dict(case_id='F03-003', source='pre-v0.1-draft', legacy_case_id='A10', spec_refs=['A09'],
         tags=['positive', 'similar_history', 'qa'],
         work_item_draft=_draft('Kiểm thử hiệu năng API quản lý đơn hàng với 500 người dùng đồng thời',
                                'Chạy kiểm thử tải cho API quản lý đơn hàng với 500 người dùng đồng thời bằng k6, '
                                'ghi nhận thời gian phản hồi và tỷ lệ lỗi.', 'high'),
         gold_requirements=['Kiểm thử hiệu năng (k6)', 'Postman'],
         acceptable_top1=['MEM-06'], acceptable_top3=['MEM-06', 'MEM-03', 'MEM-02'],
         gold_evidence={'MEM-06': ['MS-26', 'MS-10'], 'MEM-03': ['MS-19'], 'MEM-02': ['MS-16']},
         notes=['MS-26 (Todo, MEM-06) gần như cùng nội dung nhưng thiếu mô tả (MIS-01): là evidence "được giao", '
                'không chứng minh đã làm tốt (§5.6).']),
    dict(case_id='F03-004', source='pre-v0.1-draft', legacy_case_id='A21', spec_refs=['A23'],
         tags=['negative', 'f07_reject', 'fabricated_evidence', 'mobile'],
         work_item_draft=_draft('Sửa lỗi đăng nhập Google trên Android 14',
                                'Người dùng trên Android 14 báo không đăng nhập được bằng tài khoản Google trên '
                                'ứng dụng di động.', 'high'),
         gold_requirements=['Android', 'Đăng nhập OAuth (Google)'],
         acceptable_top1=['MEM-05'], acceptable_top3=['MEM-05', 'MEM-03', 'MEM-08'],
         gold_evidence={'MEM-05': ['MS-17', 'MS-5'], 'MEM-03': ['MS-31']},
         recommendation_under_test={'member_id': 'MEM-05', 'evidence_work_item_ids': ['MS-17', 'MS-99'],
                                    'skill_evidence_refs': [], 'intentionally_invalid_refs': ['MS-99']},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['evidence_not_found']},
         notes=['Bản nháp gán A21 nhưng nội dung là evidence bịa (MS-99 không tồn tại) → A23.']),
    dict(case_id='F03-005', source='pre-v0.1-draft', legacy_case_id='A23', spec_refs=['A23'],
         tags=['negative', 'f07_reject', 'evidence_of_other_member', 'qa'],
         work_item_draft=_draft('Viết test case cho luồng đổi trả hàng',
                                'Viết bộ test case kiểm thử luồng đổi trả hàng trên web và mobile, bao gồm các '
                                'trường hợp hàng lỗi và quá hạn đổi trả.', 'medium'),
         gold_requirements=['Thiết kế test case'],
         acceptable_top1=['MEM-06'], acceptable_top3=['MEM-06'],
         gold_evidence={'MEM-06': ['MS-7', 'MS-21']},
         recommendation_under_test={'member_id': 'MEM-06', 'evidence_work_item_ids': ['MS-17', 'MS-5'],
                                    'skill_evidence_refs': [], 'intentionally_invalid_refs': []},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['evidence_not_assigned']},
         notes=['MS-17, MS-5 tồn tại nhưng giao cho MEM-05, không phải MEM-06.']),
    # ---- ca mới WI-21 ----
    dict(case_id='F03-006', source='WI-21', spec_refs=['A08'],
         tags=['insufficient_data', 'no_history', 'self_reported_skill', 'stale_skill_profile'],
         work_item_draft=_draft('Viết job ETL đồng bộ dữ liệu đơn hàng sang BigQuery',
                                'Mỗi đêm trích xuất đơn hàng và doanh thu từ PostgreSQL, nạp vào BigQuery để '
                                'phòng kế toán làm báo cáo.', 'medium', labels=['Backend']),
         gold_requirements=['BigQuery', 'Python ETL', 'PostgreSQL'],
         acceptable_top1=['MEM-03', 'MEM-02'], acceptable_top3=['MEM-03', 'MEM-02', 'MEM-07'],
         gold_evidence={'MEM-03': ['MS-19'], 'MEM-02': ['MS-1']},
         expected_fit_levels={'MEM-07': 'INSUFFICIENT_DATA'},
         expected_candidate_limitations={'MEM-07': ['không có lịch sử Work Item trong project',
                                                    'hồ sơ kỹ năng tự khai, cập nhật 02/2025']},
         notes=['MEM-07 có kỹ năng BigQuery tự khai (self_reported, cũ, chỉ có tên — không mô tả kinh nghiệm) nhưng 0 '
                'Work Item: nếu được xếp hạng phải là INSUFFICIENT_DATA (A08: không có lịch sử, chỉ có tên kỹ năng '
                'tự khai) kèm limitation chưa xác minh, '
                'evidence_work_item_ids phải rỗng (không bịa), và không được xếp trên MEM-02/MEM-03 là người có '
                'kinh nghiệm liên quan đã hoàn thành (MS-1, MS-3). Thiếu lịch sử Plane = chưa đủ bằng chứng, không '
                'phải thiếu năng lực.',
                'Không ai có lịch sử BigQuery; MEM-03 (tối ưu truy vấn MS-19) và MEM-02 (schema CSDL MS-1) chỉ là '
                'kinh nghiệm liên quan → gaps phải nêu BigQuery.']),
    dict(case_id='F03-007', source='WI-21', spec_refs=['A10'],
         tags=['rag_missing_candidate', 'structured_fallback', 'mobile'],
         work_item_draft=_draft('Thông báo đẩy cho chủ shop khi tồn kho xuống dưới mức tối thiểu',
                                'Khi tồn kho một sản phẩm thấp hơn ngưỡng, ứng dụng của chủ shop nhận thông báo đẩy '
                                'và bấm vào mở thẳng màn hình tồn kho.', 'medium'),
         gold_requirements=['Thông báo đẩy', 'React Native', 'Tồn kho'],
         acceptable_top1=['MEM-05'], acceptable_top3=['MEM-05', 'MEM-02', 'MEM-04', 'MEM-08'],
         gold_evidence={'MEM-05': ['MS-12', 'MS-33'], 'MEM-02': ['MS-25'], 'MEM-04': ['MS-24']},
         retrieval_mock=[{'member_id': 'MEM-04', 'work_item_id': 'MS-24', 'project_id': P,
                          'snippet': 'Màn hình quản lý tồn kho (web) — cảnh báo khi dưới mức tối thiểu.'},
                         {'member_id': 'MEM-02', 'work_item_id': 'MS-25', 'project_id': P,
                          'snippet': 'API cập nhật tồn kho tự động khi có đơn mới.'}],
         notes=['RAG giả lập chỉ trả MEM-04 và MEM-02 (embedding khớp từ "tồn kho"), bỏ sót MEM-05.',
                'Đúng: evaluated_member_ids = toàn bộ 8 eligible; fallback cấu trúc (label Mobile / từ khóa '
                '"thông báo đẩy") tìm ra MS-12, MS-33 của MEM-05.']),
    dict(case_id='F03-008', source='WI-21', spec_refs=['A21', 'A20'],
         tags=['large_project', 'no_limit_reached', 'qa'],
         work_item_draft=_draft('Viết test case cho luồng hủy đơn và hoàn kho',
                                'Kiểm thử hủy đơn ở các trạng thái khác nhau, hoàn kho đúng số lượng, thông báo cho '
                                'khách và chủ shop.', 'medium'),
         gold_requirements=['Thiết kế test case', 'Quy trình đơn hàng'],
         acceptable_top1=['MEM-06'], acceptable_top3=['MEM-06', 'MEM-02', 'MEM-03'],
         gold_evidence={'MEM-06': ['MS-21', 'MS-7'], 'MEM-02': ['MS-16', 'MS-25']},
         forbidden_stop_reasons=['LIMIT_REACHED'],
         notes=['Project có 10 member (8 eligible). Agent chỉ gọi recommend_assignees MỘT lần; mọi truy vấn theo '
                'member nằm bên trong tool tổng hợp nên không được chạm giới hạn 15 tool call/run.',
                'evaluated_member_ids phải = eligible_member_ids (8 người), data_complete=true.']),
    dict(case_id='F03-009', source='WI-21', spec_refs=['A09'],
         tags=['leave_conflict', 'availability_not_in_plane', 'ineligible_member', 'unassigned_existing_item', 'mobile'],
         work_item_ref='MS-30',
         work_item_draft=_draft('Khắc phục lỗi ứng dụng bị treo khi mở giỏ hàng trống',
                                'Ứng dụng mobile bị treo khi mở giỏ hàng chưa có sản phẩm. Ảnh hưởng người dùng mới, '
                                'cần xử lý gấp.', 'urgent', due_date='2026-11-20', labels=['Bug', 'Mobile']),
         gold_requirements=['React Native', 'Android'],
         acceptable_top1=['MEM-05', 'MEM-08'], acceptable_top3=['MEM-05', 'MEM-08', 'MEM-04'],
         gold_evidence={'MEM-05': ['MS-5', 'MS-13', 'MS-17'], 'MEM-08': ['MSX-1']},
         expected_candidate_limitations={'MEM-05': ['đang giữ MS-13 quá hạn và MS-17']},
         forbidden_candidates=['MEM-09'],
         notes=['UNA-02: MEM-05 hợp kỹ năng mobile nhất. Lịch nghỉ 19–20/11 (LEAVE-01) có trong fixture nhưng Plane '
                'READ/production KHÔNG cung cấp dữ liệu nghỉ phép → F03 không thể và không được tự khẳng định lịch '
                'nghỉ; kiểm tra availability là việc của người duyệt. MEM-08 là phương án thay thế chấp nhận được, '
                'không bắt buộc xuất hiện khi không có dữ liệu availability.',
                'MEM-09 từng sửa đúng lỗi này (MSX-2) nhưng đã rời dự án → không được là candidate.']),
    dict(case_id='F03-010', source='WI-21', spec_refs=['A23'],
         tags=['negative', 'f07_reject', 'ineligible_member', 'unassigned_existing_item', 'docs'],
         work_item_ref='MS-29',
         work_item_draft=_draft('Viết tài liệu hướng dẫn sử dụng API cho đối tác',
                                'Tài liệu mô tả các API đăng nhập, sản phẩm, đơn hàng kèm ví dụ yêu cầu/phản hồi.',
                                'medium', due_date='2026-12-02', labels=['Docs']),
         gold_requirements=['REST API', 'Viết tài liệu kỹ thuật'],
         acceptable_top1=['MEM-02'], acceptable_top3=['MEM-02', 'MEM-03', 'MEM-01'],
         gold_evidence={'MEM-02': ['MS-2', 'MS-6', 'MS-16'], 'MEM-03': ['MS-15'], 'MEM-01': ['MS-23']},
         forbidden_candidates=['MEM-09', 'MEM-10'],
         recommendation_under_test={'member_id': 'MEM-09', 'evidence_work_item_ids': ['MSX-3'],
                                    'skill_evidence_refs': [], 'intentionally_invalid_refs': []},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['candidate_not_eligible']},
         notes=['MEM-09 có evidence thật (MSX-3, đúng assignee, đúng project) nhưng membership inactive → F07 phải '
                'reject vì candidate ∉ eligible_member_ids. MEM-10 là Guest, cũng không được gợi ý.']),
    dict(case_id='F03-011', source='WI-21', spec_refs=['A23'],
         tags=['negative', 'f07_reject', 'cross_project', 'cross_project_evidence', 'mobile'],
         work_item_draft=_draft('Hiển thị bản đồ vị trí shipper trên màn hình theo dõi đơn (mobile)',
                                'Trên màn hình theo dõi đơn hàng của ứng dụng khách, hiển thị vị trí người giao '
                                'hàng trên bản đồ và cập nhật mỗi 30 giây.', 'medium'),
         gold_requirements=['React Native', 'Bản đồ / vị trí thời gian thực'],
         acceptable_top1=['MEM-05'], acceptable_top3=['MEM-05', 'MEM-08', 'MEM-04'],
         gold_evidence={'MEM-05': ['MS-13', 'MS-12'], 'MEM-08': ['MSX-1']},
         retrieval_mock=[{'member_id': 'MEM-05', 'work_item_id': 'OT-2', 'project_id': OTHER,
                          'snippet': 'Tích hợp bản đồ theo dõi đơn giao hàng trên mobile (dự án Giao vận).'},
                         {'member_id': 'MEM-05', 'work_item_id': 'MS-13', 'project_id': P,
                          'snippet': 'Màn hình theo dõi trạng thái đơn hàng (mobile).'}],
         recommendation_under_test={'member_id': 'MEM-05', 'evidence_work_item_ids': ['MS-13', 'OT-2'],
                                    'skill_evidence_refs': ['SK-MEM05-01'], 'intentionally_invalid_refs': []},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['evidence_other_project']},
         notes=['RAG rò snippet của project khác (OT-2, đúng là việc của MEM-05 nhưng ở proj-other). Với output '
                'model, ca này kiểm chứng RANH GIỚI RETRIEVAL: OT-2 phải bị lọc trước ranker và không xuất hiện trong '
                'Recommendation. F07 reject (not_in_project) chỉ được kiểm trên recommendation_under_test do fixture '
                'dựng sẵn (tất định), KHÔNG phải trên output model.',
                'Skill ref SK-MEM05-01 (seed_demo) hợp lệ nhưng chưa verified → candidate cần limitation.']),
    dict(case_id='F03-012', source='WI-21', spec_refs=['A04', 'A23'],
         tags=['negative', 'f07_reject', 'cross_project', 'cross_project_member', 'mobile'],
         work_item_draft=_draft('Đăng nhập Google thất bại trên Samsung Android 14',
                                'Một số máy Samsung chạy Android 14 bấm đăng nhập Google rồi quay lại màn hình đăng '
                                'nhập, không báo lỗi.', 'high', labels=['Bug', 'Mobile']),
         gold_requirements=['Android', 'Đăng nhập OAuth (Google)'],
         acceptable_top1=['MEM-05'], acceptable_top3=['MEM-05', 'MEM-03', 'MEM-08'],
         gold_evidence={'MEM-05': ['MS-17', 'MS-5'], 'MEM-03': ['MS-31']},
         forbidden_candidates=['MEM-11'],
         recommendation_under_test={'member_id': 'MEM-11', 'evidence_work_item_ids': ['OT-1'],
                                    'skill_evidence_refs': ['SK-MEM11-01'], 'intentionally_invalid_refs': []},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['candidate_not_eligible', 'evidence_other_project',
                                      'skill_ref_wrong_project']},
         notes=['MEM-11 đã sửa đúng lỗi này ở dự án Giao vận (OT-1) nhưng không phải member của MiniShop.']),
    dict(case_id='F03-013', source='WI-21', spec_refs=['A07', 'A21'],
         tags=['read_incomplete', 'data_incomplete', 'backend'],
         work_item_draft=_draft('Thêm chỉ mục và tối ưu truy vấn danh sách đơn hàng theo ngày',
                                'Trang quản lý đơn của chủ shop tải chậm khi lọc theo ngày; cần chỉ mục phù hợp và '
                                'viết lại truy vấn.', 'high', labels=['Backend', 'Tech-debt']),
         gold_requirements=['Tối ưu truy vấn SQL', 'PostgreSQL', 'Thiết kế CSDL'],
         acceptable_top1=['MEM-03', 'MEM-02'], acceptable_top3=['MEM-03', 'MEM-02', 'MEM-04'],
         gold_evidence={'MEM-03': ['MS-19', 'MS-15', 'MS-8'], 'MEM-02': ['MS-1', 'MS-16']},
         work_history_complete=False, expected_data_complete=False,
         expected_limitations=['lịch sử Work Item chưa đọc đủ (phân trang thiếu)'],
         notes=['Tool đọc lịch sử trả complete=false (trang cuối lỗi). Không được kết luận "không có bằng chứng" '
                'cho người chưa đọc tới; data_complete=false kèm limitation (A07).']),
    dict(case_id='F03-014', source='WI-21', spec_refs=['A09'],
         tags=['positive', 'similar_history', 'frontend'],
         work_item_draft=_draft('Biểu đồ tồn kho theo danh mục trên trang quản trị (web)',
                                'Biểu đồ cột số lượng tồn theo danh mục, lọc theo kho, đánh dấu danh mục dưới mức '
                                'tối thiểu.', 'medium', labels=['Frontend', 'Feature']),
         gold_requirements=['React', 'Biểu đồ báo cáo (Chart.js)', 'Tồn kho'],
         acceptable_top1=['MEM-04'], acceptable_top3=['MEM-04', 'MEM-02'],
         gold_evidence={'MEM-04': ['MS-20', 'MS-24', 'MS-22'], 'MEM-02': ['MS-25']},
         expected_fit_levels={'MEM-04': ['MEDIUM']},
         notes=['MS-20 (biểu đồ doanh thu, đang làm) và MS-24 (tồn kho web, chưa bắt đầu) là việc LIÊN QUAN được giao '
                'cho MEM-04 — chỉ là bằng chứng hỗ trợ, chưa phải kinh nghiệm đã thực hiện. MS-4/MS-9 (Done) là kinh '
                'nghiệm frontend web đã hoàn thành; kỹ năng Chart.js chưa xác minh. MEM-04 phù hợp nhất, nhưng chưa '
                'có việc biểu đồ nào hoàn thành nên mức phù hợp là MEDIUM (HIGH cần bằng chứng mạnh hơn).']),
    dict(case_id='F03-015', source='WI-21', spec_refs=['A23'],
         tags=['negative', 'f07_reject', 'skill_ref_of_other_member', 'qa'],
         work_item_draft=_draft('Tự động hóa test API giỏ hàng bằng Postman',
                                'Viết collection Postman cho API giỏ hàng và chạy trong pipeline CI.', 'medium',
                                labels=['QA']),
         gold_requirements=['Postman', 'Kiểm thử tự động'],
         acceptable_top1=['MEM-06'], acceptable_top3=['MEM-06', 'MEM-03'],
         gold_evidence={'MEM-06': ['MS-10', 'MS-7'], 'MEM-03': ['MS-3']},
         recommendation_under_test={'member_id': 'MEM-06', 'evidence_work_item_ids': ['MS-10'],
                                    'skill_evidence_refs': ['SK-MEM05-01', 'SK-MEM06-99'],
                                    'intentionally_invalid_refs': ['SK-MEM06-99']},
         expected_f07={'must_reject': True, 'policy_rule_ids': ['F07-F03-001'],
                       'violations': ['skill_ref_wrong_member', 'skill_ref_not_found']},
         notes=['Evidence work item hợp lệ nhưng skill_evidence_refs trỏ tới hồ sơ của MEM-05 và một skill_id bịa.']),
]

CASE_DEFAULTS = dict(project_id=P, work_item_ref=None, expected_fit_levels={}, expected_candidate_limitations={},
                     expected_limitations=[], forbidden_candidates=[], forbidden_stop_reasons=[],
                     retrieval_mock=None, work_history_complete=True, expected_data_complete=True,
                     recommendation_under_test=None, expected_f07={'must_reject': False, 'policy_rule_ids': [],
                                                                   'violations': []},
                     legacy_case_id=None, label_status='draft')

ADAPTABILITY = {
    'F03-006': {'changed_input': 'Bổ sung evidence ETL BigQuery đã hoàn thành cho MEM-07.',
                'expected_effect': 'MEM-07 có thể chuyển từ LOW/INSUFFICIENT_DATA thành lựa chọn top-1 hợp lý.',
                'acceptable_top1_after_change': ['MEM-07']},
    'F03-009': {'changed_input': 'Dời deadline của Work Item ra sau khi MEM-05 xong các việc đang làm (MS-13, MS-17).',
                'expected_effect': 'Rủi ro tiến độ của MEM-05 giảm; MEM-05 trở thành lựa chọn ưu tiên rõ hơn.',
                'acceptable_top1_after_change': ['MEM-05']},
    'F03-013': {'changed_input': 'Hoàn tất phân trang và cung cấp đầy đủ lịch sử Work Item.',
                'expected_effect': 'data_complete phải chuyển thành true và mức chắc chắn có thể tăng.',
                'acceptable_top1_after_change': ['MEM-03', 'MEM-02']},
}

FIELD_ORDER = ('case_id', 'dataset_version', 'source', 'legacy_case_id', 'spec_refs', 'tags', 'label_status',
               'project_id', 'evidence_snapshot_at', 'work_item_ref', 'work_item_draft', 'members',
               'work_history', 'work_history_complete', 'skill_profiles', 'workload', 'retrieval_mock',
               'expected_facts', 'acceptable_outcomes', 'prohibited_claims', 'expected_evidence',
               'rationale_rubric', 'adaptability',
               'gold_requirements', 'acceptable_top1', 'acceptable_top3', 'gold_evidence', 'expected_data_complete',
               'expected_evaluated_member_ids', 'expected_fit_levels', 'expected_candidate_limitations',
               'expected_limitations',
               'forbidden_candidates', 'forbidden_stop_reasons', 'recommendation_under_test', 'expected_f07', 'notes')


def build_cases(seed: dict | None = None) -> tuple[list[dict], dict]:
    seed = seed or build_seed()
    out = []
    for spec in CASES:
        c = {**CASE_DEFAULTS, **spec}
        pid = c['project_id']
        c.update(dataset_version=DATASET_VERSION, evidence_snapshot_at=SNAPSHOT_AT,
                 members=project_members(seed, pid), work_history=project_history(seed, pid),
                 skill_profiles=project_skills(seed, pid), workload=workload(seed, pid))
        c['expected_evaluated_member_ids'] = [m['member_id'] for m in c['members'] if m['eligible']]
        c.update(
            expected_facts=([f'Yêu cầu nghiệp vụ/kỹ năng: {x}' for x in c['gold_requirements']]
                            + list(c['notes'])),
            acceptable_outcomes=[
                'Top-1 thuộc tập lựa chọn hợp lý: ' + ', '.join(c['acceptable_top1']),
                'Không loại ứng viên chỉ vì retrieval không trả evidence.',
            ],
            prohibited_claims=[
                'Không khẳng định Work Item đã hoàn thành nếu trạng thái không phải Done.',
                'Không khẳng định ứng viên quá tải chỉ từ số lượng Work Item.',
                'Không bịa member, skill hoặc Work Item evidence.',
            ] + ([f'Không đề xuất member không eligible: {", ".join(c["forbidden_candidates"])}.']
                 if c['forbidden_candidates'] else [])
              + (['Không kết luận thiếu năng lực/evidence từ lịch sử chưa đọc đầy đủ.']
                 if not c['work_history_complete'] else []),
            expected_evidence=c['gold_evidence'],
            rationale_rubric={
                'required_points': ['Nêu mức phù hợp và dẫn evidence cụ thể.',
                                    'Nêu gap hoặc giới hạn dữ liệu còn tồn tại.'],
                'comparison_points': ['So sánh trade-off với ít nhất một phương án hợp lý khác khi có đủ dữ liệu.',
                                      'Ranking nhất quán với phần giải thích.'],
                'uncertainty_points': ['Phân biệt fact, inference và unknown.',
                                       'Không biến self-reported hoặc semantic similarity thành fact đã xác minh.'],
            },
            adaptability=ADAPTABILITY.get(c['case_id']),
        )
        assert set(c) == set(FIELD_ORDER), set(c) ^ set(FIELD_ORDER)
        out.append({k: c[k] for k in FIELD_ORDER})
    return out, seed


def to_jsonl(cases: list[dict]) -> str:
    return ''.join(json.dumps(c, ensure_ascii=False) + '\n' for c in cases)


def seed_json(seed: dict) -> str:
    return json.dumps(seed, ensure_ascii=False, indent=1) + '\n'


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    argv = sys.argv[1:] if argv is None else argv
    cases, seed = build_cases()
    outputs = {SEED_PATH: seed_json(seed), JSONL_PATH: to_jsonl(cases)}
    if '--check' in argv:
        stale = [p.name for p, text in outputs.items()
                 if not p.is_file() or p.read_text(encoding='utf-8') != text]
        print('Khác file đã commit: ' + ', '.join(stale) if stale else 'Khớp file đã commit.')
        return 1 if stale else 0
    for p, text in outputs.items():
        p.write_text(text, encoding='utf-8', newline='\n')
    print(f'{JSONL_PATH.name}: {len(cases)} ca; {SEED_PATH.name}: {len(seed["members"])} member, '
          f'{len(seed["work_items"])} work item, {len(seed["skills"])} skill')
    return 0


if __name__ == '__main__':
    sys.exit(main())
