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
    token = os.getenv(WRITE_TOKEN_ENV, '').strip()
    if not token:
        raise WriteCredentialError('Thiếu PLANE_WRITE_TOKEN trong môi trường của process F08 (không fallback token READ)')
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


def get_plane_write_config() -> PlaneWriteConfig:
    """Đọc credential ghi lúc gọi (PlaneWriteAdapter.from_env — đường WRITE thật duy nhất).

    BẮT BUỘC PLANE_WRITE_TOKEN cấp trực tiếp trong môi trường process F08 (D05/Q02); thiếu/rỗng → fail closed
    TRƯỚC khi dựng write adapter. KHÔNG fallback sang token READ (PLANE_API_TOKEN/PLANE_API_KEY), kể cả khi
    USE_MOCK_PLANE=true — chế độ mock/offline dùng MockPlaneWriteAdapter, không đọc credential. Message lỗi không
    bao giờ chứa giá trị secret.
    """
    token, source = get_plane_write_token(), WRITE_TOKEN_ENV
    slug = os.getenv(WORKSPACE_SLUG_ENV, '').strip()
    if not slug:
        raise WriteCredentialError('Thiếu PLANE_WORKSPACE_SLUG')
    base_url = next((v.strip() for v in (os.getenv(n, '') for n in BASE_URL_ENVS) if v.strip()), '')
    if not base_url:
        raise WriteCredentialError('Thiếu PLANE_API_BASE_URL (hoặc PLANE_API_HOST_URL)')
    if not base_url.lower().startswith(('https://', 'http://')):
        raise WriteCredentialError('PLANE_API_BASE_URL phải bắt đầu bằng http:// hoặc https://')
    return PlaneWriteConfig(token=token, workspace_slug=slug, base_url=base_url.rstrip('/'), token_source=source)


__all__ = ['ROLE_ENV', 'WriteCredentialError', 'PlaneWriteConfig', 'get_plane_write_token', 'get_plane_write_config']
