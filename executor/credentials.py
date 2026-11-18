"""Nơi DUY NHẤT đọc PLANE_WRITE_TOKEN (Q02, D05). Chỉ process F08 được gọi.

Process F08 khởi động với TASKMATE_PROCESS_ROLE=executor và PLANE_WRITE_TOKEN do môi trường
của riêng nó cấp (không nằm trong file .env dùng chung — shared.config.load_dotenv bỏ qua key này).
Agent, UI, F03 không được import module này; test tests/test_config.py kiểm tra điều đó.
"""
from __future__ import annotations

import os

from shared.config import WRITE_TOKEN_ENV

ROLE_ENV = 'TASKMATE_PROCESS_ROLE'


class WriteCredentialError(RuntimeError):
    pass


def get_plane_write_token() -> str:
    if os.getenv(ROLE_ENV) != 'executor':
        raise WriteCredentialError('Plane WRITE token chỉ dành cho process F08 (TASKMATE_PROCESS_ROLE=executor)')
    token = os.getenv(WRITE_TOKEN_ENV, '')
    if not token:
        raise WriteCredentialError('Thiếu PLANE_WRITE_TOKEN trong môi trường của process F08')
    return token
