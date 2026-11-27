"""Cấu hình dùng chung. Không chứa credential ghi Plane.

- Đọc biến môi trường LÚC GỌI load_settings(), không phải lúc import (test và .env mới có tác dụng).
- load_dotenv() nạp file .env (không cần thư viện ngoài), KHÔNG ghi đè biến đã có, và luôn BỎ QUA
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

    def __repr__(self) -> str:  # không in token ra log
        return f'Settings(app_env={self.app_env!r}, use_mock_plane={self.use_mock_plane}, plane_api_token=***)'


def load_settings() -> Settings:
    s = Settings(
        app_env=os.getenv('APP_ENV', 'development'),
        schema_version=os.getenv('SCHEMA_VERSION', '1.2.0'),
        llm_model=os.getenv('LLM_MODEL', 'claude-sonnet-5-5'),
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


def load_dotenv(path: str | Path = '.env') -> list[str]:
    """Nạp KEY=VALUE từ file .env vào os.environ. Trả về các key đã nạp.

    Không ghi đè biến đã có; bỏ qua dòng trống/comment; luôn bỏ qua PLANE_WRITE_TOKEN.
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
        if key.upper() == WRITE_TOKEN_ENV or key in os.environ:
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded
