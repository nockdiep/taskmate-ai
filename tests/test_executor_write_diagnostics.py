"""F08 PlaneWriteAdapter — chẩn đoán an toàn khi Plane trả 4xx (offline, transport giả; KHÔNG ghi Plane thật).

Live 2026-11-23: cả 3 lần CREATE thật nhận HTTP 400 nhưng adapter bỏ body lỗi → không biết trường nào bị từ chối.
Kiểm: chỉ TÊN trường (khóa JSON hợp lệ, tối đa 10) vào thông báo/log; không nội dung thông báo, giá trị hay token;
phân loại FAILED/VALIDATION_FAILED, không retry, 2xx/5xx giữ nguyên.
"""
from __future__ import annotations

import json
import logging

import pytest

from executor.write_adapter import PlaneWriteAdapter
from shared.models import CreateWorkItemPayload, ErrorCode

P = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
TOKEN = 'plane-write-SECRET-token'
SECRET = 'SECRET-USER-TEXT'


class Transport:
    def __init__(self, status, body):
        self.status, self.body, self.calls = status, body, []

    def send(self, method, url, *, headers, body, timeout_s):
        self.calls.append((method, url, json.loads(body.decode('utf-8')) if body else None))
        raw = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode('utf-8')
        return self.status, raw


def _create(transport, **payload):
    adapter = PlaneWriteAdapter(token=TOKEN, workspace_slug='unit-team', base_url='https://api.plane.so',
                                transport=transport)
    return adapter.execute(project_id=P, payload=CreateWorkItemPayload(title='Hạng mục', **payload), timeout_s=5,
                           external_ref='act-1:1')


@pytest.mark.parametrize('body, fields', [
    ({'external_id': [f'bad {SECRET}'], 'name': ['This field is required.']}, 'external_id, name'),
    ({'error': f'Something about {SECRET}'}, 'error'),
    ({'assignees': [f'Invalid pk "{SECRET}" - object does not exist.']}, 'assignees'),
    ({'non_field_errors': [f"Assignees ['{SECRET}'] are not active members of this project"]},
     'non_field_errors, assignees'),
    ({'error': 'html content is not valid'}, 'error, description_html'),
])
def test_4xx_reports_only_field_names_never_messages_values_or_token(body, fields, caplog):
    t = Transport(400, body)
    with caplog.at_level(logging.WARNING, logger='executor.write_adapter'):
        res = _create(t)
    assert res.status.value == 'FAILED' and res.error_code == ErrorCode.VALIDATION_FAILED and len(t.calls) == 1
    assert res.safe_message == f'Plane từ chối CREATE (HTTP 400; trường: {fields})'
    blob = res.safe_message + ' '.join(r.getMessage() for r in caplog.records)
    assert SECRET not in blob and TOKEN not in blob and 'required' not in blob
    assert any(fields in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize('body', [b'not json', b'', [1, 2], {'bad key!': ['x'], '0digit': ['y']},
                                  {f'k{i}': ['x'] for i in range(20)}])
def test_unusable_or_oversized_error_bodies_are_bounded(body):
    res = _create(Transport(422, body))
    assert res.status.value == 'FAILED' and res.error_code == ErrorCode.VALIDATION_FAILED
    msg = res.safe_message
    if isinstance(body, dict) and len(body) == 20:
        assert msg.count(',') == 9                                   # tối đa 10 tên trường
    elif isinstance(body, dict):
        assert msg == 'Plane từ chối CREATE (HTTP 422)'               # khóa không hợp lệ bị bỏ
    else:
        assert msg == 'Plane từ chối CREATE (HTTP 422)'


@pytest.mark.parametrize('status, code', [(401, ErrorCode.AUTH_FAILED), (403, ErrorCode.FORBIDDEN),
                                          (404, ErrorCode.NOT_FOUND), (429, ErrorCode.RATE_LIMITED)])
def test_other_4xx_classification_unchanged(status, code):
    res = _create(Transport(status, {'detail': 'x'}))
    assert res.status.value == 'FAILED' and res.error_code == code
    assert res.safe_message == f'Plane từ chối CREATE (HTTP {status}; trường: detail)'


def test_5xx_stays_unknown_and_2xx_unchanged():
    assert _create(Transport(500, {'error': 'x'})).error_code == ErrorCode.UNKNOWN_WRITE_RESULT
    ok = _create(Transport(201, {'id': 'wi-new'}))
    assert ok.status.value == 'SUCCESS' and ok.plane_work_item_id == 'wi-new' and ok.safe_message is None
