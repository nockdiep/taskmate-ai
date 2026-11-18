"""D03 test vector. Mọi cài đặt hash (kể cả ngôn ngữ khác) phải ra đúng VECTOR_CANONICAL và VECTOR_SHA256.
Đổi hai giá trị này = đổi hợp đồng → tăng SCHEMA_VERSION và báo cả nhóm."""
import hashlib
import unicodedata

import pytest

from shared.hashing import CanonicalJSONError, canonical_json, compute_payload_hash, compute_source_hash, normalize_source_text
from shared.models import CreateWorkItemPayload, UpdateWorkItemPayload, payload_for_hash

VECTOR_CANONICAL = (
    '{"action_id":"act-vector-1","operation":"CREATE_WORK_ITEM","payload":{"acceptance_criteria":null,'
    '"assignee_ids":["m-nam"],"cycle_id":null,"description":null,"due_date":"2026-11-27","label_ids":null,'
    '"operation":"CREATE_WORK_ITEM","priority":"medium","title":"Xây dựng API đăng nhập JWT"},'
    '"project_id":"proj-demo","revision":1}'
)
VECTOR_SHA256 = '16c149eec1df3369ca217ada3f6d2c6c0f7f8b4861244ddbdd5bfba15c01b584'
TITLE = 'Xây dựng API đăng nhập JWT'


def vec_hash(payload, revision=1):
    return compute_payload_hash(action_id='act-vector-1', project_id='proj-demo', operation=payload.operation,
                                revision=revision, payload=payload)


def vector_payload(**kw):
    d = dict(title=TITLE, priority='medium', due_date='2026-11-27', assignee_ids=['m-nam'])
    d.update(kw)
    return CreateWorkItemPayload(**d)


def test_vector_canonical_bytes_and_hash():
    p = vector_payload()
    doc = {'action_id': 'act-vector-1', 'operation': 'CREATE_WORK_ITEM', 'payload': payload_for_hash(p),
           'project_id': 'proj-demo', 'revision': 1}
    assert canonical_json(doc).decode('utf-8') == VECTOR_CANONICAL
    assert hashlib.sha256(VECTOR_CANONICAL.encode('utf-8')).hexdigest() == VECTOR_SHA256
    assert vec_hash(p) == VECTOR_SHA256


def test_nfd_vietnamese_gives_same_hash():
    nfd = unicodedata.normalize('NFD', TITLE)
    assert nfd != TITLE
    assert vec_hash(vector_payload(title=nfd)) == VECTOR_SHA256


def test_hash_changes_with_revision_or_content():
    assert vec_hash(vector_payload(), revision=2) != VECTOR_SHA256
    assert vec_hash(vector_payload(priority='high')) != VECTOR_SHA256


def test_create_omitted_equals_null_update_does_not():
    assert vec_hash(vector_payload(description=None)) == VECTOR_SHA256
    a = UpdateWorkItemPayload(work_item_id='w1', title='A')
    b = UpdateWorkItemPayload(work_item_id='w1', title='A', description=None)
    assert vec_hash(a) != vec_hash(b)


def test_floats_and_non_ascii_keys_rejected():
    with pytest.raises(CanonicalJSONError):
        canonical_json({'x': 1.5})
    with pytest.raises(CanonicalJSONError):
        canonical_json({'khóa': 1})


def test_source_hash_normalizes_newlines_and_nfc():
    text = 'Chốt: Nam làm API\r\nĐề xuất: 2FA'
    assert compute_source_hash(text) == compute_source_hash(unicodedata.normalize('NFD', text).replace('\r\n', '\n'))
    assert normalize_source_text(text)[6:9] == 'Nam'
