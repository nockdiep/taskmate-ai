"""WI-14 (F08) — Plane WRITE adapter. CHỈ dùng trong process F08 (executor/), không export sang plane/ hay Agent.

Hai hiện thực cùng interface `execute(project_id=, payload=, timeout_s=, external_ref=None) -> WriteResult`:

- PlaneWriteAdapter      gọi Plane REST API v1 (header X-API-Key). Credential qua executor.credentials
                         (PLANE_WRITE_TOKEN, fallback PLANE_API_KEY/PLANE_API_TOKEN; TASKMATE_PROCESS_ROLE=executor).
- MockPlaneWriteAdapter  ghi vào snapshot cùng định dạng `fixtures/plane_mock_snapshot_v1.json`, nên
                         `read_adapter()` (PlaneMockAdapter) đọc lại đúng dữ liệu đã ghi để đối soát.
                         4 mode: success | partial | unknown | read-back.

Quy tắc an toàn WRITE (SPEC §9, File 02 §9, D3 "timeout CREATE không blind retry"):
- Mỗi request gửi ĐÚNG 1 lần. Adapter không bao giờ retry; WriteResult.retryable luôn False
  (shared.errors.default_retryable(..., is_write=True)). Quyết định đối soát/retry thuộc F08.
- Timeout, lỗi mạng sau khi request có thể đã rời client, HTTP 408/5xx, hoặc 2xx không đọc được id
  → step UNKNOWN, kết quả UNKNOWN_RESULT kèm ErrorCode.UNKNOWN_WRITE_RESULT; dừng ngay các step sau.
- Chỉ khi CHẮC CHẮN request chưa gửi (DNS lỗi, connection refused, cert sai, hết deadline trước khi gửi,
  payload không ánh xạ được) mới là FAILED. HTTP 4xx là từ chối dứt khoát → FAILED.
- Không log/không trả token, body request hay response thô.

Ánh xạ payload → Plane:
- CREATE: POST .../issues/ {name, description_html, priority, target_date, assignees, labels[, external_*]};
  cycle_id là step riêng ATTACH_CYCLE: POST .../cycles/{cycle_id}/cycle-issues/ {issues: [id]}.
  CREATE thành công + ATTACH_CYCLE lỗi → PARTIAL_SUCCESS (có plane_work_item_id).
- UPDATE: PATCH .../issues/{id}/ chỉ với patch_dict() (trường bỏ trống = giữ nguyên, null = xóa).
- ASSIGN: PATCH .../issues/{id}/ {assignees: [...]} — THAY danh sách assignee (Plane không có "thêm 1").
- acceptance_criteria được ghép vào description_html (Plane không có trường riêng), dưới tiêu đề
  "<p><strong>Acceptance criteria</strong></p><ul>…</ul>". UPDATE chỉ gửi MỘT trong hai trường → adapter GET
  description_html hiện tại, tách theo tiêu đề đó, thay đúng phần được sửa và giữ nguyên phần kia.
  GET lỗi → FAILED (chưa ghi gì; GET an toàn nên không phải UNKNOWN). Giới hạn: giữa GET và PATCH có cửa sổ
  TOCTOU nhỏ — F07 đã chặn bằng before_state_fingerprint ngay trước đó; HTML do người sửa trên UI Plane làm
  mất tiêu đề → toàn bộ được coi là description.
"""
from __future__ import annotations

import copy
import html
import itertools
import json
import logging
import re
import socket
import ssl
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, Union
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import quote

from pydantic import Field, model_validator

from plane.mcp_read_adapter import error_code_for_status
from plane.mock_adapter import DEFAULT_SNAPSHOT, PlaneMockAdapter, load_fixture
from shared.errors import default_retryable
from shared.models import (
    UPDATE_PATCH_FIELDS,
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    ErrorCode,
    ExecutionAttemptStatus,
    ExecutionStep,
    NonEmptyStr,
    Operation,
    Priority,
    StrictModel,
    UpdateWorkItemPayload,
    WorkItemDetail,
)

logger = logging.getLogger(__name__)

WritePayload = Union[CreateWorkItemPayload, UpdateWorkItemPayload, AssignPayload, AttachCyclePayload]
StepName = Literal['CREATE', 'ATTACH_CYCLE', 'UPDATE', 'ASSIGN', 'READBACK']

EXTERNAL_SOURCE = 'taskmate'
AC_HEADING = 'Acceptance criteria'
REST_PROVENANCE = 'plane-rest-v1'

_UNKNOWN_MSG = 'không rõ kết quả ghi (timeout/lỗi mạng/5xx) — KHÔNG retry, cần đối soát bằng read-back'


# ============================================================================ kết quả

class WriteResult(StrictModel):
    """Kết quả MỘT lần thực thi. status suy ra từ steps; retryable luôn False (WRITE không retry mù)."""

    operation: Operation
    project_id: NonEmptyStr
    status: ExecutionAttemptStatus
    steps: list[ExecutionStep] = Field(min_length=1)
    plane_work_item_id: str | None = None
    error_code: ErrorCode | None = None
    retryable: bool = False
    safe_message: str | None = None
    provenance: NonEmptyStr

    @model_validator(mode='after')
    def consistent(self):
        if self.status != derive_status(self.steps):
            raise ValueError('status không khớp với steps')
        if self.status == ExecutionAttemptStatus.SUCCESS and self.error_code is not None:
            raise ValueError('SUCCESS không có error_code')
        if self.status != ExecutionAttemptStatus.SUCCESS and self.error_code is None:
            raise ValueError('kết quả không SUCCESS cần error_code')
        if self.status == ExecutionAttemptStatus.UNKNOWN_RESULT and self.error_code != ErrorCode.UNKNOWN_WRITE_RESULT:
            raise ValueError('UNKNOWN_RESULT phải mang UNKNOWN_WRITE_RESULT')
        if self.retryable:
            raise ValueError('WRITE không bao giờ retryable (File 02 §9)')
        return self


def derive_status(steps: list[ExecutionStep]) -> ExecutionAttemptStatus:
    states = {s.status for s in steps}
    if 'UNKNOWN' in states:
        return ExecutionAttemptStatus.UNKNOWN_RESULT
    if {'SUCCESS', 'FAILED'} <= states:
        return ExecutionAttemptStatus.PARTIAL_SUCCESS
    if 'FAILED' in states:
        return ExecutionAttemptStatus.FAILED
    if 'SUCCESS' in states:
        return ExecutionAttemptStatus.SUCCESS
    raise ValueError('cần ít nhất một step SUCCESS/FAILED/UNKNOWN')


def _ok(step: StepName) -> ExecutionStep:
    return ExecutionStep(step=step, status='SUCCESS')


def _failed(step: StepName, code: ErrorCode) -> ExecutionStep:
    return ExecutionStep(step=step, status='FAILED', error_code=code)


def _unknown(step: StepName) -> ExecutionStep:
    return ExecutionStep(step=step, status='UNKNOWN', error_code=ErrorCode.UNKNOWN_WRITE_RESULT)


def _skipped(step: StepName) -> ExecutionStep:
    return ExecutionStep(step=step, status='SKIPPED')


def _finish(operation: Operation, project_id: str, steps: list[ExecutionStep], work_item_id: str | None,
            messages: list[str], provenance: str) -> WriteResult:
    status = derive_status(steps)
    code: ErrorCode | None = None
    if status == ExecutionAttemptStatus.UNKNOWN_RESULT:
        code = ErrorCode.UNKNOWN_WRITE_RESULT
    elif status != ExecutionAttemptStatus.SUCCESS:
        code = next(s.error_code for s in steps if s.status == 'FAILED')
    uniq = list(dict.fromkeys(m for m in messages if m))
    return WriteResult(
        operation=operation, project_id=project_id, status=status, steps=steps, plane_work_item_id=work_item_id,
        error_code=code, retryable=default_retryable(code, is_write=True) if code else False,
        safe_message='; '.join(uniq) or None, provenance=provenance,
    )


# ============================================================================ ánh xạ payload → Plane

class WritePreconditionError(Exception):
    """Payload không gửi được (phát hiện TRƯỚC khi gửi) → FAILED, chắc chắn chưa ghi gì."""

    def __init__(self, code: ErrorCode, safe_message: str):
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


EMPTY_HTML = '<p></p>'
_AC_MARKER_RE = re.compile(r'<p[^>]*>\s*<strong[^>]*>\s*' + re.escape(AC_HEADING) + r'\s*</strong>\s*</p>',
                           re.IGNORECASE)
_BREAK_RE = re.compile(r'<br\s*/?>|</p>|</li>|</h[1-6]>|</div>', re.IGNORECASE)
_TAG_RE = re.compile(r'<[^>]+>')


def _description_html(description: str | None) -> str:
    return '<p>' + html.escape(description).replace('\n', '<br/>') + '</p>' if description else ''


def _ac_html(acceptance_criteria: list[str] | None) -> str:
    if not acceptance_criteria:
        return ''
    items = ''.join(f'<li>{html.escape(c)}</li>' for c in acceptance_criteria)
    return f'<p><strong>{AC_HEADING}</strong></p><ul>{items}</ul>'


def render_description(description: str | None, acceptance_criteria: list[str] | None) -> tuple[str, str]:
    """(description_html, plain_text). plain_text là bản đọc-lại mong đợi (description_stripped)."""
    text_parts: list[str] = []
    if description:
        text_parts.append(description)
    if acceptance_criteria:
        text_parts.append(AC_HEADING + '\n' + '\n'.join(acceptance_criteria))
    return (_description_html(description) + _ac_html(acceptance_criteria)) or EMPTY_HTML, '\n\n'.join(text_parts)


def split_description_html(current_html: str | None) -> tuple[str, str]:
    """Tách description_html hiện tại thành (phần description, phần acceptance criteria)."""
    if not current_html or current_html.strip() == EMPTY_HTML:
        return '', ''
    m = _AC_MARKER_RE.search(current_html)
    if m is None:
        return current_html, ''
    desc = current_html[:m.start()]
    return ('' if desc.strip() in ('', EMPTY_HTML) else desc), current_html[m.start():]


def html_to_text(value: str | None) -> str:
    """Xấp xỉ description_stripped của Plane (dùng cho mock)."""
    text = html.unescape(_TAG_RE.sub('', _BREAK_RE.sub('\n', value or '')))
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def needs_current_description(payload: UpdateWorkItemPayload) -> bool:
    sent = payload.model_fields_set & UPDATE_PATCH_FIELDS
    return ('description' in sent) != ('acceptance_criteria' in sent)


def build_create_body(payload: CreateWorkItemPayload, external_ref: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {'name': payload.title}
    if payload.description or payload.acceptance_criteria:
        body['description_html'] = render_description(payload.description, payload.acceptance_criteria)[0]
    if payload.priority is not None:
        body['priority'] = payload.priority.value
    if payload.due_date is not None:
        body['target_date'] = payload.due_date.isoformat()
    if payload.assignee_ids:
        body['assignees'] = list(payload.assignee_ids)
    if payload.label_ids:
        body['labels'] = list(payload.label_ids)
    if external_ref:
        body['external_source'] = EXTERNAL_SOURCE
        body['external_id'] = external_ref
    return body


def build_update_body(payload: UpdateWorkItemPayload, current_html: str | None = None) -> dict[str, Any]:
    """current_html: description_html hiện tại trên Plane — BẮT BUỘC khi patch chỉ có description hoặc chỉ có
    acceptance_criteria, để giữ nguyên phần không sửa."""
    patch = payload.patch_dict()
    has_desc, has_ac = 'description' in patch, 'acceptance_criteria' in patch
    body: dict[str, Any] = {}
    if 'title' in patch:
        body['name'] = patch['title']
    if has_desc and has_ac:
        body['description_html'] = render_description(payload.description, payload.acceptance_criteria)[0]
    elif has_desc or has_ac:
        if current_html is None:
            raise WritePreconditionError(ErrorCode.VALIDATION_FAILED,
                                         'thiếu description_html hiện tại để ghép (chưa ghi gì)')
        cur_desc, cur_ac = split_description_html(current_html)
        new_desc = _description_html(payload.description) if has_desc else cur_desc
        new_ac = _ac_html(payload.acceptance_criteria) if has_ac else cur_ac
        body['description_html'] = (new_desc + new_ac) or EMPTY_HTML
    if 'priority' in patch:
        body['priority'] = patch['priority'] or Priority.NONE.value
    if 'due_date' in patch:
        body['target_date'] = patch['due_date']  # None = xóa
    if 'label_ids' in patch:
        body['labels'] = list(patch['label_ids'])
    return body


def build_assign_body(payload: AssignPayload) -> dict[str, Any]:
    return {'assignees': list(payload.assignee_ids)}


def build_attach_cycle_body(work_item_id: str) -> dict[str, Any]:
    return {'issues': [work_item_id]}


# ============================================================================ đối soát read-back

def expected_readback(payload: WritePayload) -> dict[str, Any]:
    """Trường WorkItemDetail mong đợi sau khi ghi thành công (chỉ những trường payload quyết định)."""
    if isinstance(payload, CreateWorkItemPayload):
        plain = render_description(payload.description, payload.acceptance_criteria)[1]
        return {
            'title': payload.title, 'description': plain or None, 'priority': payload.priority or Priority.NONE,
            'due_date': payload.due_date, 'label_ids': list(payload.label_ids or []),
            'assignee_ids': list(payload.assignee_ids or []), 'cycle_id': payload.cycle_id,
        }
    if isinstance(payload, UpdateWorkItemPayload):
        sent = payload.model_fields_set & UPDATE_PATCH_FIELDS
        out: dict[str, Any] = {}
        if 'title' in sent:
            out['title'] = payload.title
        if 'description' in sent and 'acceptance_criteria' in sent:
            out['description'] = render_description(payload.description, payload.acceptance_criteria)[1] or None
        # chỉ một nửa: phần còn lại không biết trước → readback_mismatches kiểm tra tiền tố/hậu tố
        if 'priority' in sent:
            out['priority'] = payload.priority or Priority.NONE
        if 'due_date' in sent:
            out['due_date'] = payload.due_date
        if 'label_ids' in sent:
            out['label_ids'] = list(payload.label_ids or [])
        return out
    if isinstance(payload, AssignPayload):
        return {'assignee_ids': list(payload.assignee_ids)}
    if isinstance(payload, AttachCyclePayload):
        return {'cycle_id': payload.cycle_id}
    raise TypeError('payload không phải OperationPayload')


def _squash(text: str | None) -> str:
    return ''.join((text or '').split())


def readback_mismatches(detail: WorkItemDetail, payload: WritePayload) -> list[str]:
    """Tên các trường đọc lại KHÔNG khớp payload. Rỗng = khớp.
    description so sánh bỏ khoảng trắng (Plane tự strip HTML); label/assignee so như tập hợp."""
    bad: list[str] = []
    for name, want in expected_readback(payload).items():
        got = getattr(detail, name)
        if name in ('label_ids', 'assignee_ids'):
            same = set(got) == set(want)
        elif name == 'description':
            same = _squash(got) == _squash(want)
        else:
            same = got == want
        if not same:
            bad.append(name)
    if isinstance(payload, UpdateWorkItemPayload) and needs_current_description(payload):
        # build_update_body ghép: [description mới | cũ] + [khối AC mới | cũ]. Phần KHÔNG sửa chưa biết trước, nhưng
        # phần đã sửa phải khớp CHÍNH XÁC và đúng ranh giới khối AC — không chấp nhận chỉ trùng tiền tố/hậu tố (PR-2).
        got = _squash(detail.description)
        heading = _squash(AC_HEADING)
        if 'description' in payload.model_fields_set:
            want = _squash(render_description(payload.description, None)[1])
            rest = got[len(want):] if got.startswith(want) else None
            ok = rest is not None and (rest == '' or (rest.startswith(heading) and rest.count(heading) == 1))
        else:
            want = _squash(render_description(None, payload.acceptance_criteria)[1])
            if want:
                head = got[:-len(want)] if got.endswith(want) else None
                ok = head is not None and heading not in head
            else:
                ok = heading not in got
        if not ok:
            bad.append('description')
    return bad


# ============================================================================ khung chung

def _check_text(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} phải là chuỗi khác rỗng')


class _WriteFlow:
    """Điều phối step chung cho adapter thật và mock. Lớp con hiện thực 4 hook, mỗi hook = ĐÚNG 1 request."""

    provenance: str = 'unset'

    # ---- hook: trả (ExecutionStep, work_item_id | None, safe_message | None)
    def _send_create(self, project_id: str, payload: CreateWorkItemPayload, body: dict[str, Any],
                     timeout_s: float) -> tuple[ExecutionStep, str | None, str | None]:
        raise NotImplementedError

    def _send_patch(self, step: StepName, project_id: str, work_item_id: str, payload: WritePayload,
                    body: dict[str, Any], timeout_s: float) -> tuple[ExecutionStep, str | None]:
        raise NotImplementedError

    def _send_attach_cycle(self, project_id: str, work_item_id: str, cycle_id: str,
                           timeout_s: float) -> tuple[ExecutionStep, str | None]:
        raise NotImplementedError

    def _fetch_description_html(self, project_id: str, work_item_id: str,
                                timeout_s: float) -> tuple[str | None, ErrorCode | None]:
        """READ an toàn trước UPDATE một nửa. Trả (html, None) hoặc (None, mã lỗi). Không bao giờ ghi."""
        raise NotImplementedError

    def _after(self, result: WriteResult, payload: WritePayload, deadline: float) -> WriteResult:
        return result

    # ---- public
    def execute(self, *, project_id: str, payload: WritePayload, timeout_s: float,
                external_ref: str | None = None) -> WriteResult:
        """Thực thi payload ĐÃ được F07 revalidate. Không retry. external_ref (vd. f'{action_id}:{revision}')
        gắn vào CREATE làm external_id để đối soát khi UNKNOWN."""
        _check_text(project_id, 'project_id')
        if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or not (0 < timeout_s <= 300):
            raise ValueError('timeout_s phải trong (0, 300]')
        if external_ref is not None:
            _check_text(external_ref, 'external_ref')
        if not isinstance(payload, (CreateWorkItemPayload, UpdateWorkItemPayload, AssignPayload, AttachCyclePayload)):
            raise TypeError('payload phải là CreateWorkItemPayload/UpdateWorkItemPayload/AssignPayload/AttachCyclePayload')
        deadline = time.monotonic() + timeout_s
        steps: list[ExecutionStep] = []
        msgs: list[str | None] = []
        work_item_id: str | None

        if isinstance(payload, CreateWorkItemPayload):
            step, work_item_id, msg = self._send_create(project_id, payload, build_create_body(payload, external_ref),
                                                        self._remaining(deadline))
            steps.append(step)
            msgs.append(msg)
            if payload.cycle_id is not None:
                if step.status != 'SUCCESS' or not work_item_id:
                    steps.append(_skipped('ATTACH_CYCLE'))
                else:
                    steps.append(self._attach(project_id, work_item_id, payload.cycle_id, deadline, msgs))
        elif isinstance(payload, AttachCyclePayload):
            work_item_id = payload.work_item_id
            steps.append(self._attach(project_id, work_item_id, payload.cycle_id, deadline, msgs))
        else:
            name: StepName = 'UPDATE' if isinstance(payload, UpdateWorkItemPayload) else 'ASSIGN'
            work_item_id = payload.work_item_id
            try:
                if name == 'ASSIGN':
                    body = build_assign_body(payload)
                else:
                    current_html = None
                    if needs_current_description(payload):
                        current_html, code = self._fetch_description_html(project_id, work_item_id,
                                                                           self._remaining(deadline))
                        if code is not None:
                            raise WritePreconditionError(
                                code, 'không đọc được mô tả hiện tại để ghép description/acceptance_criteria '
                                      '(chưa ghi gì)')
                    body = build_update_body(payload, current_html)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WritePreconditionError(ErrorCode.TIMEOUT, 'hết thời gian trước PATCH (request chưa gửi)')
            except WritePreconditionError as exc:
                steps.append(_failed(name, exc.code))
                msgs.append(exc.safe_message)
            else:
                step, msg = self._send_patch(name, project_id, work_item_id, payload, body, remaining)
                steps.append(step)
                msgs.append(msg)

        result = _finish(payload.operation, project_id, steps, work_item_id, [m for m in msgs if m], self.provenance)
        return self._after(result, payload, deadline)

    def _attach(self, project_id: str, work_item_id: str, cycle_id: str, deadline: float,
                msgs: list[str | None]) -> ExecutionStep:
        remaining = deadline - time.monotonic()
        if remaining <= 0:  # chưa gửi → thất bại dứt khoát, không phải UNKNOWN
            msgs.append('hết thời gian trước khi gắn cycle (request chưa gửi)')
            return _failed('ATTACH_CYCLE', ErrorCode.TIMEOUT)
        step, msg = self._send_attach_cycle(project_id, work_item_id, cycle_id, remaining)
        msgs.append(msg)
        return step

    @staticmethod
    def _remaining(deadline: float) -> float:
        return max(0.001, deadline - time.monotonic())


# ============================================================================ adapter thật (REST)

class RequestNotSentError(Exception):
    """Transport CHẮC CHẮN request chưa rời client (DNS, connection refused, cert sai)."""


class HttpTransport(Protocol):
    def send(self, method: str, url: str, *, headers: dict[str, str], body: bytes | None,
             timeout_s: float) -> tuple[int, bytes]:
        """Gửi ĐÚNG 1 lần. Trả (status, body) cho MỌI HTTP status; RequestNotSentError nếu chắc chắn chưa gửi;
        mọi exception khác được coi là "có thể đã gửi" → UNKNOWN."""
        ...


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    """Không theo redirect: urllib đổi POST→GET khi redirect, có thể biến lỗi thành "2xx" giả."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_NOT_SENT_REASONS = (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)


class UrllibTransport:
    """Transport mặc định, chỉ dùng stdlib. Không retry, không theo redirect."""

    def __init__(self) -> None:
        self._opener = urlrequest.build_opener(_NoRedirect())

    def send(self, method: str, url: str, *, headers: dict[str, str], body: bytes | None,
             timeout_s: float) -> tuple[int, bytes]:
        req = urlrequest.Request(url, data=body, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout_s) as resp:
                return resp.status, resp.read()
        except urlerror.HTTPError as exc:
            try:
                data = exc.read()
            except Exception:
                data = b''
            return exc.code, data
        except urlerror.URLError as exc:
            if isinstance(exc.reason, _NOT_SENT_REASONS):
                raise RequestNotSentError(type(exc.reason).__name__) from None
            raise


def classify_write_status(status: int) -> tuple[Literal['SUCCESS', 'FAILED', 'UNKNOWN'], ErrorCode | None]:
    """HTTP status của một request GHI. 408/5xx: server có thể đã ghi → UNKNOWN (không bao giờ FAILED)."""
    if 200 <= status < 300:
        return 'SUCCESS', None
    if status == 408 or status >= 500:
        return 'UNKNOWN', ErrorCode.UNKNOWN_WRITE_RESULT
    if status == 401:
        return 'FAILED', ErrorCode.AUTH_FAILED
    if status == 403:
        return 'FAILED', ErrorCode.FORBIDDEN
    if status == 404:
        return 'FAILED', ErrorCode.NOT_FOUND
    if status == 429:
        return 'FAILED', ErrorCode.RATE_LIMITED
    if 400 <= status < 500:
        return 'FAILED', ErrorCode.VALIDATION_FAILED
    return 'FAILED', ErrorCode.UPSTREAM_ERROR  # 1xx/3xx: endpoint không xử lý request


def _q(value: str) -> str:
    return quote(value, safe='')


_ERROR_FIELD = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
_VALIDATION_HINTS = (
    (re.compile(r'Assignees \[.*\] are not active members of this project'), 'assignees'),
    (re.compile(r'Labels \[.*\] do not belong to this project'), 'labels'),
    (re.compile(r'Invalid HTML passed|html content is not valid'), 'description_html'),
    (re.compile(r'Start date cannot exceed target date'), 'target_date'),
)


def _error_fields(raw: bytes | None) -> list[str]:
    """Tên trường trong body lỗi 4xx của Plane (DRF: {"field": ["..."]} / {"error": "..."}). CHỈ trả tên khóa hợp lệ
    (tối đa 10) — không đọc nội dung thông báo hay giá trị (có thể chứa dữ liệu người dùng)."""
    try:
        data = json.loads(raw.decode('utf-8')) if raw else None
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    fields = [k for k in data if isinstance(k, str) and _ERROR_FIELD.fullmatch(k)]
    for key in ('non_field_errors', 'error'):
        messages = data.get(key)
        if isinstance(messages, str):
            messages = [messages]
        if isinstance(messages, list):
            fields.extend(field for pattern, field in _VALIDATION_HINTS
                          if any(isinstance(msg, str) and pattern.fullmatch(msg) for msg in messages))
    return list(dict.fromkeys(fields))[:10]


class PlaneWriteAdapter(_WriteFlow):
    """Ghi Plane qua REST API v1. Mỗi request đúng 1 lần; mọi kết quả mơ hồ → UNKNOWN_WRITE_RESULT."""

    provenance = REST_PROVENANCE
    execution_adapter = REST_PROVENANCE

    def __init__(self, *, token: str, workspace_slug: str, base_url: str, transport: HttpTransport | None = None,
                 token_source: str = 'explicit'):
        _check_text(token, 'token')
        _check_text(workspace_slug, 'workspace_slug')
        _check_text(base_url, 'base_url')
        if not base_url.lower().startswith(('https://', 'http://')):
            raise ValueError('base_url phải bắt đầu bằng http:// hoặc https://')
        root = base_url.rstrip('/')
        if not root.endswith('/api/v1'):
            root += '/api/v1'
        self._token = token
        self._root = f'{root}/workspaces/{_q(workspace_slug)}'
        self._transport: HttpTransport = transport or UrllibTransport()
        self.token_source = token_source

    @classmethod
    def from_env(cls, *, transport: HttpTransport | None = None) -> 'PlaneWriteAdapter':
        from executor.credentials import get_plane_write_config  # chỉ process F08 (role guard ở đó)

        cfg = get_plane_write_config()
        return cls(token=cfg.token, workspace_slug=cfg.workspace_slug, base_url=cfg.base_url,
                   transport=transport, token_source=cfg.token_source)

    def __repr__(self) -> str:
        return f'PlaneWriteAdapter(root={self._root!r}, token_source={self.token_source!r}, token=***)'

    # ---- 1 request
    def _send(self, step: StepName, method: str, path: str, body: dict[str, Any],
              timeout_s: float) -> tuple[ExecutionStep, Any, str | None]:
        headers = {'X-API-Key': self._token, 'Content-Type': 'application/json', 'Accept': 'application/json',
                   'User-Agent': 'taskmate-f08'}
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        try:
            status, raw = self._transport.send(method, self._root + path, headers=headers, body=data,
                                               timeout_s=timeout_s)
        except RequestNotSentError as exc:
            logger.warning('F08 %s: request chưa gửi (%s) → FAILED', step, exc)
            return _failed(step, ErrorCode.UPSTREAM_ERROR), None, 'không kết nối được Plane (request chưa gửi)'
        except Exception as exc:  # timeout / mạng sau khi gửi / lỗi lạ: KHÔNG biết đã ghi chưa → không retry
            logger.warning('F08 %s: %s → UNKNOWN_WRITE_RESULT (không retry)', step, type(exc).__name__)
            return _unknown(step), None, _UNKNOWN_MSG
        outcome, code = classify_write_status(status)
        logger.info('F08 %s: HTTP %s → %s', step, status, outcome)
        if outcome == 'UNKNOWN':
            return _unknown(step), None, _UNKNOWN_MSG
        if outcome == 'FAILED':
            fields = _error_fields(raw) if 400 <= status < 500 else []
            if fields:   # chẩn đoán an toàn: CHỈ tên trường Plane báo lỗi, không nội dung/giá trị
                logger.warning('F08 %s: HTTP %s, Plane báo lỗi ở trường: %s', step, status, ', '.join(fields))
            detail = f'; trường: {", ".join(fields)}' if fields else ''
            return _failed(step, code), None, f'Plane từ chối {step} (HTTP {status}{detail})'
        try:
            parsed = json.loads(raw.decode('utf-8')) if raw else None
        except (UnicodeDecodeError, ValueError):
            parsed = None
        return _ok(step), parsed, None

    # ---- hooks
    def _send_create(self, project_id, payload, body, timeout_s):
        step, data, msg = self._send('CREATE', 'POST', f'/projects/{_q(project_id)}/issues/', body, timeout_s)
        if step.status != 'SUCCESS':
            return step, None, msg
        wid = data.get('id') if isinstance(data, dict) else None
        if not isinstance(wid, str) or not wid.strip():
            # Plane đã nhận (2xx) nhưng không biết id → item có thể đã tồn tại: KHÔNG được coi là FAILED.
            return _unknown('CREATE'), None, 'Plane trả 2xx nhưng thiếu id work item — cần đối soát'
        return step, wid, None

    def _send_patch(self, step, project_id, work_item_id, payload, body, timeout_s):
        result, _, msg = self._send(step, 'PATCH', f'/projects/{_q(project_id)}/issues/{_q(work_item_id)}/',
                                    body, timeout_s)
        return result, msg

    def _fetch_description_html(self, project_id, work_item_id, timeout_s):
        headers = {'X-API-Key': self._token, 'Accept': 'application/json', 'User-Agent': 'taskmate-f08'}
        url = f'{self._root}/projects/{_q(project_id)}/issues/{_q(work_item_id)}/'
        try:
            status, raw = self._transport.send('GET', url, headers=headers, body=None, timeout_s=timeout_s)
        except (TimeoutError, socket.timeout):
            return None, ErrorCode.TIMEOUT
        except Exception as exc:  # GET: không ghi gì → lỗi dứt khoát, không phải UNKNOWN
            logger.warning('F08 GET mô tả hiện tại lỗi: %s', type(exc).__name__)
            return None, ErrorCode.UPSTREAM_ERROR
        if not 200 <= status < 300:
            return None, error_code_for_status(status)  # cùng bảng mã READ của plane/ (G08, WI-18)
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return None, ErrorCode.UPSTREAM_ERROR
        if not isinstance(data, dict) or data.get('id') != work_item_id or 'description_html' not in data:
            return None, ErrorCode.UPSTREAM_ERROR  # không chứng minh được nội dung hiện tại → không ghép mù
        value = data['description_html']
        if value is None:
            return '', None
        return (value, None) if isinstance(value, str) else (None, ErrorCode.UPSTREAM_ERROR)

    def _send_attach_cycle(self, project_id, work_item_id, cycle_id, timeout_s):
        result, _, msg = self._send('ATTACH_CYCLE', 'POST',
                                    f'/projects/{_q(project_id)}/cycles/{_q(cycle_id)}/cycle-issues/',
                                    build_attach_cycle_body(work_item_id), timeout_s)
        return result, msg


# ============================================================================ mock

MockWriteMode = Literal['success', 'partial', 'unknown', 'read-back']
MOCK_WRITE_MODES: tuple[str, ...] = ('success', 'partial', 'unknown', 'read-back')
_MOCK_NS = uuid.UUID('6f1c3a52-5e0b-4c47-9d0e-7a2b8c1d4e90')


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class MockPlaneWriteAdapter(_WriteFlow):
    """Mock WRITE — KHÔNG chứng minh Plane thật hỗ trợ ghi (G05/G06 vẫn PENDING).

    "Server" là `self.snapshot` (cùng định dạng snapshot READ). Mọi ghi thành công đều cập nhật snapshot, nên
    `read_adapter()` (PlaneMockAdapter) đọc lại được dữ liệu đã ghi ở MỌI mode — dùng cho đối soát.

    - success    mọi step thành công.
    - partial    CREATE có cycle_id: tạo item OK (trả plane_work_item_id) nhưng ATTACH_CYCLE FAILED
                 (`partial_error_code`) → PARTIAL_SUCCESS. ATTACH_CYCLE đứng riêng cũng FAILED. Op khác: OK.
    - unknown    step đầu tiên giả lập timeout sau khi gửi → UNKNOWN_RESULT + UNKNOWN_WRITE_RESULT, các step sau
                 SKIPPED. `unknown_applied=True` (mặc định): server THỰC SỰ đã ghi (ca nguy hiểm nhất cho blind
                 retry); False: server chưa ghi. `unknown_step='ATTACH_CYCLE'` (WI-18): CREATE thành công bình
                 thường, chỉ bước ATTACH_CYCLE bị timeout sau khi gửi (UNKNOWN_RESULT có plane_work_item_id).
    - read-back  như success, rồi đọc lại qua PlaneMockAdapter và so với payload → thêm step READBACK
                 (khớp: SUCCESS; lệch/không đọc được: UNKNOWN).

    Item/cycle/project không có trong snapshot → FAILED NOT_FOUND (như HTTP 404, chưa ghi gì).
    `requests` ghi lại MỌI request "đã gửi" để test khẳng định không có retry.
    """

    def __init__(self, mode: MockWriteMode = 'success', *, snapshot: dict[str, Any] | None = None,
                 snapshot_path: str | Path = DEFAULT_SNAPSHOT, unknown_applied: bool = True,
                 partial_error_code: ErrorCode = ErrorCode.VALIDATION_FAILED,
                 unknown_step: Literal['first', 'ATTACH_CYCLE'] = 'first',
                 clock: Callable[[], datetime] | None = None, id_factory: Callable[[], str] | None = None):
        if mode not in MOCK_WRITE_MODES:
            raise ValueError(f'mode phải là một trong {MOCK_WRITE_MODES}')
        if unknown_step not in ('first', 'ATTACH_CYCLE'):
            raise ValueError("unknown_step phải là 'first' hoặc 'ATTACH_CYCLE'")
        self.unknown_step = unknown_step
        if partial_error_code == ErrorCode.UNKNOWN_WRITE_RESULT:
            raise ValueError('partial_error_code phải là lỗi dứt khoát, không phải UNKNOWN_WRITE_RESULT')
        self.mode = mode
        self.snapshot: dict[str, Any] = copy.deepcopy(snapshot) if snapshot is not None else load_fixture(snapshot_path)
        self.unknown_applied = unknown_applied
        self.partial_error_code = partial_error_code
        self.execution_adapter = 'mock-write'
        self.provenance = f'mock-write:{mode}:{self.snapshot.get("dataset_version", "?")}'
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        counter = itertools.count(1)
        used_ids = set(self.snapshot.get('issue_details', {}))
        for listing in self.snapshot.get('project_issues', {}).values():
            rows = listing if isinstance(listing, list) else listing['results']
            used_ids.update(row['id'] for row in rows)
        candidates = (str(uuid.uuid5(_MOCK_NS, f'mock-write-{n}')) for n in counter)
        available = (wid for wid in candidates if wid not in used_ids)
        self._new_id = id_factory or available.__next__
        self._lock = threading.RLock()
        self._requests: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []  # GET an toàn (không tính vào requests ghi)

    @property
    def requests(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._requests)

    def read_adapter(self, mode: str = 'success', **kwargs: Any) -> PlaneMockAdapter:
        """PlaneMockAdapter trên trạng thái server HIỆN TẠI (bản chụp tại lúc gọi)."""
        with self._lock:
            return PlaneMockAdapter(mode, snapshot=self.snapshot, **kwargs)

    # ---- trạng thái server giả
    def _project_exists(self, project_id: str) -> bool:
        return any(p.get('id') == project_id for p in self.snapshot.get('projects', []))

    def _issue_list(self, project_id: str) -> dict[str, Any]:
        raw = self.snapshot.setdefault('project_issues', {}).setdefault(
            project_id, {'total_count': 0, 'count': 0, 'results': []})
        if isinstance(raw, list):
            raw = {'total_count': len(raw), 'count': len(raw), 'results': raw}
            self.snapshot['project_issues'][project_id] = raw
        return raw

    def _detail(self, project_id: str, work_item_id: str) -> dict[str, Any] | None:
        d = self.snapshot.get('issue_details', {}).get(work_item_id)
        if d is None:
            return None
        owner = d.get('project')
        owner = owner.get('id') if isinstance(owner, dict) else owner
        return d if owner == project_id else None

    def _cycle_exists(self, project_id: str, cycle_id: str) -> bool:
        raw = self.snapshot.get('cycles', {}).get(project_id) or []
        rows = raw if isinstance(raw, list) else raw.get('results', [])
        return any(r.get('id') == cycle_id for r in rows)

    def _default_state(self, project_id: str) -> str | None:
        raw = self.snapshot.get('states', {}).get(project_id) or []
        rows = raw if isinstance(raw, list) else raw.get('results', [])
        backlog = next((r for r in rows if r.get('group') == 'backlog'), None)
        row = backlog or (rows[0] if rows else None)
        return row.get('id') if row else None

    def _touch(self, project_id: str, detail: dict[str, Any], now: str) -> None:
        detail['updated_at'] = now
        for row in self._issue_list(project_id)['results']:
            if row.get('id') == detail['id']:
                row['name'] = detail['name']
                row['priority'] = {'id': detail.get('priority') or 'none', 'label': None, 'key': None}
                row['updated_at'] = now

    def _record(self, step: StepName, project_id: str, work_item_id: str | None, outcome: str, applied: bool) -> None:
        self._requests.append({'step': step, 'project_id': project_id, 'work_item_id': work_item_id,
                               'outcome': outcome, 'applied': applied})

    def _first_unknown(self) -> bool:
        """CREATE/UPDATE/ASSIGN (luôn là step đầu) có giả lập UNKNOWN không."""
        return self.mode == 'unknown' and self.unknown_step == 'first'

    def _attach_unknown(self) -> bool:
        """ATTACH_CYCLE giả lập UNKNOWN: khi nó là step đầu (ATTACH đứng riêng) hoặc unknown_step='ATTACH_CYCLE'.
        Với CREATE+cycle ở unknown_step='first', CREATE đã UNKNOWN nên ATTACH bị SKIPPED, không tới đây."""
        return self.mode == 'unknown'

    # ---- hooks
    def _send_create(self, project_id, payload, body, timeout_s):
        with self._lock:
            if not self._project_exists(project_id):
                self._record('CREATE', project_id, None, 'FAILED', False)
                return _failed('CREATE', ErrorCode.NOT_FOUND), None, 'Plane từ chối CREATE (HTTP 404)'
            apply = not self._first_unknown() or self.unknown_applied
            wid = None
            if apply:
                now = _iso(self._clock())
                wid = self._new_id()
                listing = self._issue_list(project_id)
                seq = max((int(r.get('sequence_id') or 0) for r in listing['results']), default=0) + 1
                state = self._default_state(project_id)
                priority = (payload.priority or Priority.NONE).value
                listing['results'].append({
                    'id': wid, 'name': payload.title, 'sequence_id': seq,
                    'state': {'id': state, 'name': None, 'color': None, 'group': None},
                    'priority': {'id': priority, 'label': None, 'key': None},
                    'created_at': now, 'updated_at': now,
                })
                listing['count'] = listing['total_count'] = len(listing['results'])
                self.snapshot.setdefault('issue_details', {})[wid] = {
                    'id': wid, 'name': payload.title, 'sequence_id': seq,
                    'assignees': list(payload.assignee_ids or []), 'labels': list(payload.label_ids or []),
                    'cycle_id': None, 'priority': priority,
                    'target_date': payload.due_date.isoformat() if payload.due_date else None,
                    'state': state, 'state_group': 'backlog', 'completed_at': None,
                    'description_stripped': html_to_text(body.get('description_html')),
                    'description_html': body.get('description_html', EMPTY_HTML),
                    'external_source': body.get('external_source'), 'external_id': body.get('external_id'),
                    'project': project_id, 'created_at': now, 'updated_at': now,
                }
            if self._first_unknown():
                self._record('CREATE', project_id, wid, 'UNKNOWN', apply)
                return _unknown('CREATE'), None, _UNKNOWN_MSG  # client KHÔNG biết id dù server có thể đã tạo
            self._record('CREATE', project_id, wid, 'SUCCESS', True)
            return _ok('CREATE'), wid, None

    def _send_patch(self, step, project_id, work_item_id, payload, body, timeout_s):
        with self._lock:
            detail = self._detail(project_id, work_item_id)
            if detail is None:
                self._record(step, project_id, work_item_id, 'FAILED', False)
                return _failed(step, ErrorCode.NOT_FOUND), f'Plane từ chối {step} (HTTP 404)'
            apply = not self._first_unknown() or self.unknown_applied
            if apply:
                if 'name' in body:
                    detail['name'] = body['name']
                if 'description_html' in body:
                    detail['description_html'] = body['description_html']
                    detail['description_stripped'] = html_to_text(body['description_html'])
                if 'priority' in body:
                    detail['priority'] = body['priority']
                if 'target_date' in body:
                    detail['target_date'] = body['target_date']
                if 'labels' in body:
                    detail['labels'] = list(body['labels'])
                if 'assignees' in body:
                    detail['assignees'] = list(body['assignees'])
                self._touch(project_id, detail, _iso(self._clock()))
            if self._first_unknown():
                self._record(step, project_id, work_item_id, 'UNKNOWN', apply)
                return _unknown(step), _UNKNOWN_MSG
            self._record(step, project_id, work_item_id, 'SUCCESS', True)
            return _ok(step), None

    def _fetch_description_html(self, project_id, work_item_id, timeout_s):
        with self._lock:
            self.reads.append({'kind': 'GET_DESCRIPTION', 'project_id': project_id, 'work_item_id': work_item_id})
            detail = self._detail(project_id, work_item_id)
            if detail is None:
                return None, ErrorCode.NOT_FOUND
            if 'description_html' in detail:
                return detail['description_html'] or '', None
            # item gốc của snapshot READ không có HTML: dựng lại từ text, không có phần AC
            return _description_html(detail.get('description_stripped') or None), None

    def _send_attach_cycle(self, project_id, work_item_id, cycle_id, timeout_s):
        with self._lock:
            detail = self._detail(project_id, work_item_id)
            if detail is None or not self._cycle_exists(project_id, cycle_id):
                self._record('ATTACH_CYCLE', project_id, work_item_id, 'FAILED', False)
                return _failed('ATTACH_CYCLE', ErrorCode.NOT_FOUND), 'Plane từ chối ATTACH_CYCLE (HTTP 404)'
            if self.mode == 'partial':
                self._record('ATTACH_CYCLE', project_id, work_item_id, 'FAILED', False)
                return (_failed('ATTACH_CYCLE', self.partial_error_code),
                        'tạo work item thành công nhưng gắn cycle thất bại')
            apply = not self._attach_unknown() or self.unknown_applied
            if apply:
                detail['cycle_id'] = cycle_id
                self._touch(project_id, detail, _iso(self._clock()))
            if self._attach_unknown():
                self._record('ATTACH_CYCLE', project_id, work_item_id, 'UNKNOWN', apply)
                return _unknown('ATTACH_CYCLE'), _UNKNOWN_MSG
            self._record('ATTACH_CYCLE', project_id, work_item_id, 'SUCCESS', True)
            return _ok('ATTACH_CYCLE'), None

    def _after(self, result: WriteResult, payload: WritePayload, deadline: float) -> WriteResult:
        if self.mode != 'read-back' or result.status != ExecutionAttemptStatus.SUCCESS or not result.plane_work_item_id:
            return result
        with self.read_adapter() as reader:
            read = reader.get_work_item(project_id=result.project_id, work_item_id=result.plane_work_item_id,
                                        timeout_s=self._remaining(deadline))
        if read.status == 'SUCCESS' and read.data is not None:
            bad = readback_mismatches(read.data, payload)
            step = _ok('READBACK') if not bad else _unknown('READBACK')
            msg = None if not bad else f'read-back lệch trường: {", ".join(bad)}'
        else:
            step, msg = _unknown('READBACK'), f'read-back không đọc được ({read.error_code or read.status})'
        msgs = [m for m in (result.safe_message, msg) if m]
        return _finish(result.operation, result.project_id, [*result.steps, step], result.plane_work_item_id,
                       msgs, self.provenance)


__all__ = [
    'WritePayload', 'WriteResult', 'WritePreconditionError', 'derive_status', 'render_description',
    'split_description_html', 'html_to_text', 'needs_current_description',
    'build_create_body', 'build_update_body', 'build_assign_body', 'build_attach_cycle_body',
    'expected_readback', 'readback_mismatches', 'classify_write_status',
    'HttpTransport', 'UrllibTransport', 'RequestNotSentError', 'PlaneWriteAdapter',
    'MockPlaneWriteAdapter', 'MockWriteMode', 'MOCK_WRITE_MODES', 'EXTERNAL_SOURCE', 'REST_PROVENANCE',
]
