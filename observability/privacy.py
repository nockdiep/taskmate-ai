"""An toàn dữ liệu cho trace/log — đặc tả Mục 10 + D24.

- redact(): key nhạy cảm (token, secret, password, api_key, authorization, …) → "***", kể cả lồng sâu.
- redact_text(): xóa "Bearer …", "PLANE_WRITE_TOKEN=…" và mọi secret đã đăng ký trong chuỗi.
- pseudonymize(): HMAC-SHA256 với salt từ biến môi trường TASKMATE_PSEUDONYM_SALT.
- text_fingerprint()/truncate_text(): chỉ lưu source_hash + độ dài, hoặc đoạn đầu đã cắt.

Module này KHÔNG đọc PLANE_WRITE_TOKEN (chỉ executor/credentials.py được đọc). Process F08 muốn
chắc chắn token không lọt vào log thì gọi register_secret(token) sau khi lấy token.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel

from shared.hashing import compute_source_hash, normalize_source_text

REDACTED = '***'

# Key chứa một trong các mẫu này (không phân biệt hoa thường) → giá trị bị thay bằng "***".
SENSITIVE_KEY_PARTS = ('token', 'secret', 'password', 'passwd', 'api_key', 'apikey',
                       'authorization', 'credential', 'private_key', 'cookie')
# Ngoại lệ: số đếm token của LLM không phải secret.
TOKEN_COUNT_KEYS = frozenset({'input_tokens', 'output_tokens', 'total_tokens', 'max_tokens',
                              'cached_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'})
# Key chứa văn bản không được log toàn văn → thay bằng text_fingerprint (hash + độ dài).
FINGERPRINT_ONLY_KEYS = frozenset({'chain_of_thought', 'reasoning', 'thinking', 'raw_prompt', 'prompt',
                                   'system_prompt', 'messages', 'meeting_text', 'transcript',
                                   'skill_profile', 'profile_text', 'resume'})
MAX_TEXT_CHARS = 1000  # chuỗi dài hơn bị cắt (kèm độ dài + hash) để không log toàn văn

_SECRET_PATTERNS = [
    (re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+'), 'Bearer ' + REDACTED),
    (re.compile(r'(?i)\b(PLANE_WRITE_TOKEN|PLANE_API_TOKEN|LLM_API_KEY|[A-Z_]*SECRET[A-Z_]*|[A-Z_]*PASSWORD[A-Z_]*)'
                r'(\s*[=:]\s*)("[^"]*"|\'[^\']*\'|\S+)'), r'\1\2' + REDACTED),
]
_registered: set[str] = set()
_reg_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    """Đăng ký một secret (ví dụ token F08 vừa lấy) để mọi chuỗi chứa nó bị thay bằng "***"."""
    if value and len(value) >= 6:
        with _reg_lock:
            _registered.add(value)


def is_sensitive_key(key: str) -> bool:
    k = key.lower()
    if k in TOKEN_COUNT_KEYS:
        return False
    return any(p in k for p in SENSITIVE_KEY_PARTS)


def redact_text(text: str) -> str:
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    with _reg_lock:
        secrets = sorted(_registered, key=len, reverse=True)
    for s in secrets:
        if s in text:
            text = text.replace(s, REDACTED)
    return text


def text_fingerprint(text: str) -> dict[str, Any]:
    """Thay cho việc lưu toàn văn: {"source_hash": sha256 (shared.hashing), "length": số ký tự sau normalize}."""
    return {'source_hash': compute_source_hash(text), 'length': len(normalize_source_text(text))}


def truncate_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Giữ max_chars ký tự đầu; phần bị cắt được ghi bằng số ký tự + 16 hex đầu của source_hash."""
    if len(text) <= max_chars:
        return text
    return f'{text[:max_chars]}…[cắt {len(text) - max_chars} ký tự; sha256={compute_source_hash(text)[:16]}]'


def to_utc_z(value: datetime) -> str:
    """D08: datetime có múi giờ → chuỗi ISO 8601 UTC hậu tố Z. Không múi giờ → ValueError."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('datetime phải có múi giờ (D08)')
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def to_jsonable(value: Any) -> Any:
    """Đưa giá trị về JSON thuần: Enum → value, datetime → UTC Z, date → ISO, model → dict."""
    if isinstance(value, BaseModel):
        return to_jsonable(value.model_dump(mode='json'))
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if isinstance(value, datetime):
        return to_utc_z(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f'key của payload phải là chuỗi, nhận {type(k).__name__}')
            out[k] = to_jsonable(v)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [to_jsonable(v) for v in items]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f'kiểu {type(value).__name__} không ghi được vào trace')


def redact(value: Any, *, max_chars: int = MAX_TEXT_CHARS) -> Any:
    """Redact đệ quy dữ liệu đã JSON hóa: key nhạy cảm → "***", key văn bản dài → fingerprint,
    chuỗi → xóa secret rồi cắt bớt nếu dài."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if is_sensitive_key(k):
                out[k] = REDACTED if v is not None else None
            elif k.lower() in FINGERPRINT_ONLY_KEYS and isinstance(v, str):
                out[k] = text_fingerprint(v)
            elif k.lower() in FINGERPRINT_ONLY_KEYS and v is not None:
                out[k] = {'omitted': True, 'type': type(v).__name__}
            else:
                out[k] = redact(v, max_chars=max_chars)
        return out
    if isinstance(value, list):
        return [redact(v, max_chars=max_chars) for v in value]
    if isinstance(value, str):
        return truncate_text(redact_text(value), max_chars)
    return value


# ----------------------------------------------------------------------------- pseudonymize

PSEUDONYM_SALT_ENV = 'TASKMATE_PSEUDONYM_SALT'
DEV_PSEUDONYM_SALT = 'taskmate-dev-only-salt-change-me'  # CHỈ dùng cho dev/test
PSEUDONYM_PREFIX = 'psn_'
_PSEUDONYM_RE = re.compile(r'^psn_[0-9a-f]{16}$')


class PseudonymizationError(RuntimeError):
    pass


def _salt() -> bytes:
    """Đọc lúc gọi. PRODUCTION (APP_ENV=production) BẮT BUỘC đặt TASKMATE_PSEUDONYM_SALT
    (chuỗi ngẫu nhiên ≥ 32 ký tự, giữ bí mật, không đổi trong suốt dự án — đổi salt thì mã giả danh đổi)."""
    salt = os.getenv(PSEUDONYM_SALT_ENV, '')
    if not salt:
        if os.getenv('APP_ENV', 'development').strip().lower() == 'production':
            raise PseudonymizationError(f'Thiếu {PSEUDONYM_SALT_ENV} ở môi trường production')
        salt = DEV_PSEUDONYM_SALT
    return salt.encode('utf-8')


def is_pseudonym(value: str) -> bool:
    return bool(_PSEUDONYM_RE.match(value))


def pseudonymize(identifier: str | None) -> str | None:
    """actor/reviewer ID → "psn_" + 16 hex đầu của HMAC-SHA256(salt, ID). Ổn định với cùng salt;
    gọi lại trên giá trị đã pseudonymize thì giữ nguyên (không băm hai lần)."""
    if identifier is None:
        return None
    if is_pseudonym(identifier):
        return identifier
    digest = hmac.new(_salt(), identifier.encode('utf-8'), hashlib.sha256).hexdigest()
    return PSEUDONYM_PREFIX + digest[:16]
