"""Golden vector cho compute_work_item_fingerprint (D19). Đổi kết quả = đổi hợp đồng với F08."""
import hashlib
import importlib.util
import json
import pathlib
from datetime import date, datetime, timezone

import pytest

from shared.models import WorkItemDetail, WorkItemSummary
from validator.fingerprint import compute_work_item_fingerprint

T = datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc)
U = datetime(2026, 11, 19, 9, 30, tzinfo=timezone.utc)

# có assignee + 2 label (thứ tự chưa sắp xếp) + due_date
WI_ASSIGNED = WorkItemSummary(work_item_id='wi-16', project_id='proj-minishop', title='Sửa lỗi treo giỏ hàng trống',
                              assignee_ids=['m-ha'], state_id='s-todo', label_ids=['l-mobile', 'l-backend'],
                              priority='low', due_date=date(2026, 11, 25), created_at=T, updated_at=U)
# có cycle, priority high, description
WI_CYCLE = WorkItemSummary(work_item_id='wi-17', project_id='proj-minishop', title='API thanh toán',
                           description='Tích hợp cổng VNPay', assignee_ids=['m-khoa'], state_id='s-doing',
                           cycle_id='c-s12', priority='high', due_date=date(2026, 11, 30), created_at=T, updated_at=U)
# không assignee, due_date null, mọi trường tùy chọn bỏ trống
WI_BARE = WorkItemSummary(work_item_id='wi-18', project_id='proj-minishop', title='Viết tài liệu', created_at=T,
                          updated_at=T)

GOLDEN = [
    (WI_ASSIGNED, 'a9e220e06f0074ebff3d7414d20aea67e7c40d8c30aeef43f2c9f16b6fd4f675'),
    (WI_CYCLE, 'a9bc98d589bb3e8c986c62ddc61f4b525c7681ff26d368c0a6672997fa0cc7f3'),
    (WI_BARE, '543c70c83f49a23daf6d63102b9893bb98592eb7efb40d4c458081341facb99f'),
]


@pytest.mark.parametrize('item,expected', GOLDEN, ids=['assigned', 'cycle', 'bare'])
def test_golden_vectors(item, expected):
    assert compute_work_item_fingerprint(item) == expected


def test_golden_bare_matches_independent_jcs():
    """Tính tay (không qua shared.hashing) để golden vector không tự tham chiếu."""
    doc = {'assignee_ids': [], 'created_at': '2026-11-18T02:00:00Z', 'cycle_id': None, 'description': None,
           'due_date': None, 'label_ids': [], 'priority': None, 'project_id': 'proj-minishop', 'state_id': None,
           'title': 'Viết tài liệu', 'updated_at': '2026-11-18T02:00:00Z', 'work_item_id': 'wi-18'}
    raw = json.dumps(doc, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    assert hashlib.sha256(raw).hexdigest() == GOLDEN[2][1]


def test_matches_executor_service_when_available():
    path = pathlib.Path('executor/service.py')
    if not path.exists() or importlib.util.find_spec('executor.service') is None:
        pytest.skip('executor/service.py chưa có trong repo')
    src = path.read_text(encoding='utf-8')
    if 'PLANE_WRITE_TOKEN' in src or 'get_plane_write_token' in src:
        pytest.skip('executor.service chạm credential — không import trong test F07')
    from executor.service import compute_work_item_fingerprint as executor_fp
    for item, expected in GOLDEN:
        assert executor_fp(item) == expected


def test_provenance_does_not_change_hash():
    a = WorkItemDetail(**WI_CYCLE.model_dump(), provenance='plane_mcp')
    b = WorkItemDetail(**WI_CYCLE.model_dump(), provenance='rest_fallback')
    assert compute_work_item_fingerprint(a) == compute_work_item_fingerprint(b) == GOLDEN[1][1]


def test_id_list_order_does_not_change_hash():
    swapped = WI_ASSIGNED.model_copy(update={'label_ids': ['l-backend', 'l-mobile']})
    assert compute_work_item_fingerprint(swapped) == GOLDEN[0][1]


def test_reconciliation_identifiers_do_not_change_hash():
    tagged = WI_ASSIGNED.model_copy(update={'external_source': 'taskmate', 'external_id': 'act-1:1'})
    assert compute_work_item_fingerprint(tagged) == GOLDEN[0][1]


@pytest.mark.parametrize('change', [
    {'title': 'Sửa lỗi treo giỏ hàng'}, {'assignee_ids': ['m-ha']}, {'assignee_ids': []},
    {'cycle_id': 'c-s13'}, {'cycle_id': None}, {'state_id': 's-done'}, {'priority': 'urgent'},
    {'due_date': None}, {'description': 'x'}, {'label_ids': ['l-backend']},
    {'updated_at': datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)},
], ids=lambda c: next(iter(c)))
def test_business_field_change_changes_hash(change):
    item, expected = GOLDEN[1]  # WI_CYCLE: mọi trường đều có giá trị khác với change
    changed = item.model_validate({**item.model_dump(), **change})
    assert compute_work_item_fingerprint(changed) != expected
