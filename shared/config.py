"""Cấu hình dùng chung. Không chứa credential ghi Plane.

- Đọc biến môi trường LÚC GỌI load_settings(), không phải lúc import (test và .env mới có tác dụng).
- load_dotenv() nạp file .env (không cần thư viện ngoài), mặc định giữ biến đã có, và luôn BỎ QUA
  PLANE_WRITE_TOKEN: token ghi chỉ được cấp riêng cho process F08 (xem executor/credentials.py).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

WRITE_TOKEN_ENV = 'PLANE_WRITE_TOKEN'
PLANE_MCP_PIN = '0.1.5'
_TRUE = {'1', 'true', 'yes', 'on'}
_FALSE = {'0', 'false', 'no', 'off'}


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == '':
        return default
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ValueError(f'{name} phải là true/false, nhận "{raw}"')


@dataclass(frozen=True)
class Settings:
    app_env: str
    schema_version: str
    llm_model: str
    embedding_model: str
    prompt_version: str
    business_timezone: str
    plane_api_base_url: str
    plane_api_token: str
    use_mock_plane: bool
    sqlite_db_path: str
    chroma_persist_dir: str
    log_level: str
    # Thêm ở cuối, có mặc định: mã cũ dựng Settings(...) không có trường này vẫn chạy (Anthropic như trước).
    llm_provider: str = 'anthropic'

    def __repr__(self) -> str:  # không in token ra log
        return f'Settings(app_env={self.app_env!r}, use_mock_plane={self.use_mock_plane}, plane_api_token=***)'


LLM_PROVIDER_ENV = 'LLM_PROVIDER'
LLM_PROVIDERS = ('anthropic', 'gemini')
DEFAULT_LLM_PROVIDER = 'anthropic'
LLM_PROVIDER_ALIASES = {'claude': 'anthropic'}   # tên sản phẩm → provider (cùng adapter, không đổi model)
DEFAULT_ANTHROPIC_MODEL = 'claude-sonnet-5-5'
# Key theo provider. Gemini KHÔNG dùng LLM_API_KEY: tránh gửi nhầm key Anthropic (cấu hình cũ) sang Google.
LLM_API_KEY_ENVS = {'anthropic': 'LLM_API_KEY', 'gemini': 'GEMINI_API_KEY'}


def llm_provider_from_env() -> str:
    """LLM_PROVIDER=anthropic|gemini (không phân biệt hoa thường). Thiếu/rỗng → anthropic (tương thích cấu hình cũ).
    Giá trị lạ → ValueError (không đoán, không tự chuyển provider)."""
    raw = (os.getenv(LLM_PROVIDER_ENV) or '').strip().lower()
    if not raw:
        return DEFAULT_LLM_PROVIDER
    raw = LLM_PROVIDER_ALIASES.get(raw, raw)
    if raw not in LLM_PROVIDERS:
        raise ValueError(f'{LLM_PROVIDER_ENV} phải là một trong {"/".join(LLM_PROVIDERS)}, nhận "{raw}"')
    return raw


def llm_api_key_env(provider: str | None = None) -> str:
    """Tên biến môi trường chứa API key của provider (mặc định: provider đang cấu hình)."""
    return LLM_API_KEY_ENVS[provider or llm_provider_from_env()]


def llm_api_key(provider: str | None = None) -> str:
    """API key của provider (đã strip; rỗng nếu chưa cấu hình). Không log giá trị."""
    return (os.getenv(llm_api_key_env(provider)) or '').strip()


def _llm_model(provider: str) -> str:
    """LLM_MODEL cho provider. Anthropic giữ mặc định cũ; Gemini BẮT BUỘC khai báo (không đoán tên model).
    Model khác họ provider (vd. provider=gemini + claude-*) → ValueError: không âm thầm gửi sai model."""
    if provider == 'anthropic':
        model = os.getenv('LLM_MODEL', DEFAULT_ANTHROPIC_MODEL)  # y hệt hành vi cũ (rỗng → launcher báo rỗng)
        if model.strip().lower().startswith(('gemini', 'models/gemini')):
            raise ValueError(f'LLM_MODEL "{model}" là model Gemini nhưng {LLM_PROVIDER_ENV}=anthropic')
        return model
    model = (os.getenv('LLM_MODEL') or '').strip()
    if not model:
        raise ValueError(f'{LLM_PROVIDER_ENV}={provider} cần LLM_MODEL (vd. tên model Gemini đầy đủ)')
    if model.lower().startswith(('claude', 'anthropic.')):
        raise ValueError(f'LLM_MODEL "{model}" là model Claude nhưng {LLM_PROVIDER_ENV}={provider}')
    return model


def load_settings() -> Settings:
    provider = llm_provider_from_env()
    s = Settings(
        app_env=os.getenv('APP_ENV', 'development'),
        schema_version=os.getenv('SCHEMA_VERSION', '1.2.0'),
        llm_model=_llm_model(provider),
        llm_provider=provider,
        embedding_model=os.getenv('EMBEDDING_MODEL', 'intfloat/multilingual-e5-small'),
        prompt_version=os.getenv('PROMPT_VERSION', 'd0-v1'),
        business_timezone=os.getenv('BUSINESS_TIMEZONE', 'Asia/Ho_Chi_Minh'),
        plane_api_base_url=os.getenv('PLANE_API_BASE_URL', ''),
        plane_api_token=os.getenv('PLANE_API_TOKEN', ''),
        use_mock_plane=_bool('USE_MOCK_PLANE', True),
        sqlite_db_path=os.getenv('SQLITE_DB_PATH', './data/taskmate.sqlite3'),
        chroma_persist_dir=os.getenv('CHROMA_PERSIST_DIR', './data/chroma'),
        log_level=os.getenv('LOG_LEVEL', 'INFO'),
    )
    ZoneInfo(s.business_timezone)  # báo lỗi sớm nếu sai tên múi giờ
    if not s.use_mock_plane and not s.plane_api_base_url:
        raise ValueError('USE_MOCK_PLANE=false cần PLANE_API_BASE_URL')
    return s


def load_dotenv(path: str | Path = '.env', *, override_keys: frozenset[str] = frozenset()) -> list[str]:
    """Nạp KEY=VALUE từ file .env vào os.environ. Trả về các key đã nạp.

    Chỉ ghi đè biến đã có nếu được chỉ định trong override_keys; luôn bỏ qua PLANE_WRITE_TOKEN.
    """
    p = Path(path)
    if not p.is_file():
        return []
    loaded: list[str] = []
    for line in p.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key.upper() == WRITE_TOKEN_ENV or (key in os.environ and key not in override_keys):
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded


def load_ui_dotenv() -> list[str]:
    """A restart from a long-lived shell must pick up the workspace's explicit auto-analysis switch."""
    return load_dotenv(override_keys=frozenset({'TASKMATE_PROACTIVE_AUTO_ANALYZE'}))
