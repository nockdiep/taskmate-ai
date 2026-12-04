"""Tiện ích dùng chung cho provider Gemini (google-genai SDK) — Agent (agent/llm_gemini.py) và F03 (f03/llm_client.py).

Chỉ chứa phần KHÔNG phụ thuộc nghiệp vụ: dựng client, schema structured output, đọc response, phân loại lỗi SDK.
Mọi chẩn đoán chỉ gồm tên lớp lỗi / HTTP status / finish_reason / số token — không prompt, không output, không key.

- Import google-genai MUỘN (trong hàm): test/CI dùng client giả không cần SDK thật, không có lời gọi mạng.
- Retry của SDK luôn TẮT (attempts=1): adapter tự retry có giới hạn trong ngân sách thời gian còn lại (như Anthropic
  khi có hạn chót) để không vượt timeout của Agent/F03 và để đếm số lần thử.
- Không gửi temperature/top_p/top_k: giữ hành vi Agent hiện tại (adapter Claude cũng không gửi) — không đổi tham số
  sampling theo provider.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

GEMINI_API_KEY_ENV = 'GEMINI_API_KEY'

# finish_reason cho thấy model/bộ lọc CHẶN output (tương đương refusal của Claude) → không dùng được, không retry.
REFUSAL_FINISH_REASONS = frozenset({
    'SAFETY', 'RECITATION', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII', 'LANGUAGE',
    'IMAGE_SAFETY', 'IMAGE_PROHIBITED_CONTENT', 'IMAGE_RECITATION',
})
TRUNCATED_FINISH_REASONS = frozenset({'MAX_TOKENS'})
OK_FINISH_REASONS = frozenset({'STOP'})
RETRYABLE_HTTP = frozenset({408, 409, 429})  # + mọi 5xx


def make_client(api_key: str, *, timeout_s: float | None = None) -> Any:
    """genai.Client cho Gemini Developer API (vertexai=False tường minh: không để biến môi trường đổi backend).
    Key truyền TƯỜNG MINH — SDK không tự đọc GOOGLE_API_KEY khác với cấu hình TaskMate."""
    from google import genai

    http_options: dict[str, Any] = {'retry_options': {'attempts': 1}}
    if timeout_s is not None:
        http_options['timeout'] = timeout_ms(timeout_s)
    return genai.Client(api_key=api_key, vertexai=False, http_options=http_options)


def timeout_ms(timeout_s: float) -> int:
    """HttpOptions.timeout của google-genai tính bằng MILLI giây."""
    return max(1, int(timeout_s * 1000))


def request_http_options(timeout_s: float) -> dict[str, Any]:
    """http_options cho MỘT lần gọi: timeout = thời gian còn lại, SDK không tự retry."""
    return {'timeout': timeout_ms(timeout_s), 'retry_options': {'attempts': 1}}


# ---------------------------------------------------------------------------------------------- schema

def _drop(key: str, value: Any) -> bool:
    """Khóa mô tả, không thuộc cấu trúc: title (chuỗi), default, examples."""
    return key in ('default', 'examples') or (key == 'title' and isinstance(value, str))


def json_schema(source: type[BaseModel] | dict[str, Any]) -> dict[str, Any]:
    """JSON Schema cho response_json_schema: thay $ref bằng định nghĩa ($defs) và bỏ khóa mô tả không thuộc cấu trúc
    (title/default/examples) — không đổi kiểu, enum, required hay additionalProperties. Schema đệ quy → ValueError
    (Gemini không hỗ trợ; contract hiện tại không có)."""
    schema = source.model_json_schema() if isinstance(source, type) else dict(source)
    defs = dict(schema.pop('$defs', {}) or {})

    def walk(node: Any, stack: frozenset[str], props: bool = False) -> Any:
        if isinstance(node, list):
            return [walk(v, stack) for v in node]
        if not isinstance(node, dict):
            return node
        if props:  # khóa là TÊN thuộc tính (có thể là "title") → giữ nguyên, chỉ duyệt giá trị
            return {k: walk(v, stack) for k, v in node.items()}
        ref = node.get('$ref')
        if isinstance(ref, str):
            name = ref.rsplit('/', 1)[-1]
            if name in stack:
                raise ValueError(f'schema đệ quy ({name}) không gửi được cho Gemini')
            if name not in defs:
                raise ValueError(f'schema thiếu định nghĩa {name}')
            target = walk(defs[name], stack | {name})
            rest = {k: v for k, v in node.items() if k != '$ref'}
            return {**target, **walk(rest, stack)}
        return {k: walk(v, stack, props=(k in ('properties', 'patternProperties')))
                for k, v in node.items() if not _drop(k, v)}

    return walk(schema, frozenset())


# ---------------------------------------------------------------------------------------------- response


def _enum_name(value: Any) -> str | None:
    if value is None:
        return None
    name = getattr(value, 'name', None)
    text = name if isinstance(name, str) else str(value)
    return text[:40]


def first_candidate(resp: Any) -> Any:
    candidates = getattr(resp, 'candidates', None) or []
    return candidates[0] if candidates else None


def finish_reason(resp: Any) -> str | None:
    cand = first_candidate(resp)
    return _enum_name(getattr(cand, 'finish_reason', None)) if cand is not None else None


def block_reason(resp: Any) -> str | None:
    """prompt_feedback.block_reason: Gemini chặn cả prompt (không có candidate)."""
    feedback = getattr(resp, 'prompt_feedback', None)
    return _enum_name(getattr(feedback, 'block_reason', None)) if feedback is not None else None


def response_text(resp: Any) -> str:
    """Ghép mọi part text KHÔNG phải thought của candidate đầu (tương tự ghép text block của Claude, bỏ thinking).
    Không dùng resp.text: thuộc tính đó ghi cảnh báo khi có part khác text."""
    cand = first_candidate(resp)
    content = getattr(cand, 'content', None) if cand is not None else None
    parts = getattr(content, 'parts', None) or []
    return ''.join(p.text for p in parts
                   if not getattr(p, 'thought', False) and isinstance(getattr(p, 'text', None), str))


def part_types(resp: Any) -> list[str]:
    """Chỉ LOẠI part (text/thought/function_call/...), không nội dung — cho chẩn đoán."""
    cand = first_candidate(resp)
    content = getattr(cand, 'content', None) if cand is not None else None
    out = []
    for p in (getattr(content, 'parts', None) or [])[:10]:
        if getattr(p, 'thought', False):
            out.append('thought')
        elif isinstance(getattr(p, 'text', None), str):
            out.append('text')
        elif getattr(p, 'function_call', None) is not None:
            out.append('function_call')
        else:
            out.append('other')
    return out


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_tokens(resp: Any) -> tuple[int | None, int | None]:
    """(input_tokens, output_tokens). output = candidates + thoughts: cùng nghĩa với output_tokens của Claude (gồm
    thinking) để số liệu agent.llm.usage / Evals so sánh được giữa provider."""
    meta = getattr(resp, 'usage_metadata', None)
    if meta is None:
        return None, None
    prompt = _int(getattr(meta, 'prompt_token_count', None))
    cand = _int(getattr(meta, 'candidates_token_count', None))
    thoughts = _int(getattr(meta, 'thoughts_token_count', None))
    output = None if cand is None and thoughts is None else (cand or 0) + (thoughts or 0)
    return prompt, output


def normalize_model(name: str | None) -> str:
    text = (name or '').strip()
    return text[len('models/'):] if text.startswith('models/') else text


def reported_model(resp: Any, configured: str) -> str:
    """Model báo trong LLMUsage. Chỉ khác tiền tố 'models/' → coi là CÙNG model (trả tên đã cấu hình); khác thật →
    trả model API báo để graph dừng LLM_UNAVAILABLE (§0.1: không đổi model giữa run)."""
    returned = getattr(resp, 'model_version', None)
    if not isinstance(returned, str) or not returned.strip():
        return configured
    return configured if normalize_model(returned) == normalize_model(configured) else returned.strip()


# ---------------------------------------------------------------------------------------------- lỗi


def classify_error(exc: BaseException) -> tuple[str, int | None] | None:
    """Phân loại lỗi khi gọi SDK: ('timeout'|'retryable'|'fatal', http_status) hoặc None nếu không phải lỗi SDK/mạng
    (lỗi lập trình → để nổi lên, không che thành LLM_UNAVAILABLE).

    - APIError (ClientError 4xx / ServerError 5xx): 408/409/429/5xx retry được; 4xx khác (400 schema, 401/403 key,
      404 model) → fatal.
    - Timeout (httpx / TimeoutError): KHÔNG retry — lần thử đã dùng hết thời gian còn lại.
    - Lỗi mạng (httpx.TransportError / ConnectionError): retry được."""
    try:
        from google.genai import errors as genai_errors
    except ImportError:  # pragma: no cover — SDK là dependency bắt buộc khi chọn gemini
        genai_errors = None
    if genai_errors is not None and isinstance(exc, genai_errors.APIError):
        code = _int(getattr(exc, 'code', None))
        retry = code is not None and (code in RETRYABLE_HTTP or code >= 500)
        return ('retryable' if retry else 'fatal'), code
    timeout_types = (TimeoutError,)
    transport_types = (ConnectionError,)

    try:
        import httpx
    except ImportError:
        pass
    else:
        timeout_types += (httpx.TimeoutException,)
        transport_types += (httpx.TransportError,)

    try:
        import httpx2
    except ImportError:
        pass
    else:
        timeout_types += (httpx2.TimeoutException,)
        transport_types += (httpx2.TransportError,)

    if isinstance(exc, timeout_types):
        return 'timeout', None
    if isinstance(exc, transport_types):
        return 'retryable', None
    return None


def error_label(exc: BaseException, status: int | None) -> str:
    """Nhãn an toàn cho chuỗi lỗi: tên lớp (+ HTTP status) — không có message (có thể chứa URL/nội dung)."""
    return f'{type(exc).__name__}({status})' if status is not None else type(exc).__name__
