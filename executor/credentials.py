"""Nơi DUY NHẤT đọc PLANE_WRITE_TOKEN (Q02, D05). Chỉ process F08 được gọi.

Process F08 khởi động với TASKMATE_PROCESS_ROLE=executor và PLANE_WRITE_TOKEN do môi trường
của riêng nó cấp (không nằm trong file .env dùng chung — shared.config.load_dotenv bỏ qua key này).
Agent, UI, F03 không được import module này; test tests/test_config.py kiểm tra điều đó.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from shared.config import WRITE_TOKEN_ENV

ROLE_ENV = 'TASKMATE_PROCESS_ROLE'
FALLBACK_TOKEN_ENVS: tuple[str, ...] = ('PLANE_API_TOKEN', 'PLANE_API_KEY')
ALLOW_FALLBACK_ENV = 'PLANE_ALLOW_TOKEN_FALLBACK'
MOCK_PLANE_ENV = 'USE_MOCK_PLANE'
_TRUE = {'1', 'true', 'yes', 'on'}
WORKSPACE_SLUG_ENV = 'PLANE_WORKSPACE_SLUG'
BASE_URL_ENVS: tuple[str, ...] = ('PLANE_API_BASE_URL', 'PLANE_API_HOST_URL')

logger = logging.getLogger(__name__)


class WriteCredentialError(RuntimeError):
    pass


def _require_executor_role() -> None:
    if os.getenv(ROLE_ENV) != 'executor':
        raise WriteCredentialError('Plane WRITE token chỉ dành cho process F08 (TASKMATE_PROCESS_ROLE=executor)')


def get_plane_write_token() -> str:
    """Bản nghiêm ngặt: chỉ nhận PLANE_WRITE_TOKEN, không fallback."""
    _require_executor_role()
    token = os.getenv(WRITE_TOKEN_ENV, '')
    if not token:
        raise WriteCredentialError('Thiếu PLANE_WRITE_TOKEN trong môi trường của process F08')
    return token


@dataclass(frozen=True)
class PlaneWriteConfig:
    """Cấu hình ghi Plane cho F08. repr không bao giờ in token."""

    token: str = field(repr=False)
    workspace_slug: str
    base_url: str
    token_source: str  # tên biến env đã cấp token — để audit biết có dùng fallback hay không

    def __repr__(self) -> str:
        return (f'PlaneWriteConfig(workspace_slug={self.workspace_slug!r}, base_url={self.base_url!r}, '
                f'token_source={self.token_source!r}, token=***)')


def token_fallback_allowed() -> bool:
    """Fallback CHỈ khi môi trường tự khai báo là test/sandbox một cách tường minh. Không đặt biến = production."""
    return any(os.getenv(name, '').strip().lower() in _TRUE for name in (ALLOW_FALLBACK_ENV, MOCK_PLANE_ENV))


def get_plane_write_config() -> PlaneWriteConfig:
    """Đọc credential ghi lúc gọi.

    Production (mặc định): BẮT BUỘC PLANE_WRITE_TOKEN riêng (D05/Q02). Chỉ khi PLANE_ALLOW_TOKEN_FALLBACK hoặc
    USE_MOCK_PLANE được đặt true/1 mới cho fallback sang token READ (PLANE_API_TOKEN → PLANE_API_KEY);
    token_source ghi lại nguồn để audit. Message lỗi không bao giờ chứa giá trị secret.
    """
    _require_executor_role()
    token, source = os.getenv(WRITE_TOKEN_ENV, ''), WRITE_TOKEN_ENV
    if not token and not token_fallback_allowed():
        raise WriteCredentialError(
            f'Thiếu PLANE_WRITE_TOKEN (fallback token READ chỉ cho phép khi {ALLOW_FALLBACK_ENV}=1 '
            f'hoặc {MOCK_PLANE_ENV}=1 — môi trường test/sandbox)')
    if not token:
        for name in FALLBACK_TOKEN_ENVS:
            token = os.getenv(name, '')
            if token:
                source = name
                logger.warning('F08 dùng token fallback từ %s (không có PLANE_WRITE_TOKEN riêng)', name)
                break
    if not token:
        raise WriteCredentialError('Thiếu PLANE_WRITE_TOKEN (và không có PLANE_API_TOKEN/PLANE_API_KEY để fallback)')
    slug = os.getenv(WORKSPACE_SLUG_ENV, '').strip()
    if not slug:
        raise WriteCredentialError('Thiếu PLANE_WORKSPACE_SLUG')
    base_url = next((v.strip() for v in (os.getenv(n, '') for n in BASE_URL_ENVS) if v.strip()), '')
    if not base_url:
        raise WriteCredentialError('Thiếu PLANE_API_BASE_URL (hoặc PLANE_API_HOST_URL)')
    if not base_url.lower().startswith(('https://', 'http://')):
        raise WriteCredentialError('PLANE_API_BASE_URL phải bắt đầu bằng http:// hoặc https://')
    return PlaneWriteConfig(token=token, workspace_slug=slug, base_url=base_url.rstrip('/'), token_source=source)


__all__ = ['ROLE_ENV', 'ALLOW_FALLBACK_ENV', 'WriteCredentialError', 'PlaneWriteConfig', 'get_plane_write_token',
           'get_plane_write_config', 'token_fallback_allowed']
