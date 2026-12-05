"""Phiên đăng nhập GIẢ LẬP phía server cho demo.

CẢNH BÁO: đây là mô phỏng để demo, KHÔNG phải xác thực/RBAC production.
- "Đăng nhập" = chọn actor/project từ danh bạ demo; không có mật khẩu, không có IdP.
- UI chỉ giữ một session token ngẫu nhiên (opaque). Mọi thông tin danh tính
  (actor_id, project_id, vai trò) nằm ở server và được tra lại từ token mỗi lần gọi.
- Backend KHÔNG BAO GIỜ đọc actor_id từ body/tham số do UI gửi (File 01 §2, File 02 §1).
Khi tích hợp thật: thay bước login_sandbox() bằng xác thực thật; phần còn lại giữ nguyên.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
from dataclasses import dataclass, field
from typing import Any
from datetime import datetime, timedelta, timezone

from shared.models import ApproverRole

SESSION_TTL = timedelta(hours=8)


@dataclass(frozen=True)
class ActorContext:
    """Danh tính do server xác lập. Chỉ backend tạo; UI chỉ đọc để hiển thị."""
    actor_id: str
    display_name: str
    project_id: str
    project_name: str
    plane_member_id: str
    taskmate_role: ApproverRole
    plane_role: str
    is_simulated: bool = True
    scope: str | None = None   # CHỈ HIỂN THỊ (workspace mode): 'WORKSPACE_OWNER' | 'PROJECT_ADMIN'; quyền = taskmate_role


@dataclass
class SessionRecord:
    session_id: str
    actor: ActorContext
    created_at: datetime
    expires_at: datetime
    chat: list[dict] = field(default_factory=list)
    revoked: bool = False
    # Câu hỏi lại của Agent đang chờ trả lời (WAIT_USER) — lưu phía server, UI chỉ nhận bản hiển thị.
    pending_clarification: Any = None
    pending_trace_id: str | None = None       # trace của yêu cầu đang chờ trả lời → câu trả lời nối tiếp cùng trace

    @property
    def thread_id(self) -> str:
        """thread_id ổn định cho hội thoại của phiên (checkpointer LangGraph thật sẽ dùng khóa này)."""
        return f'thread-{self.session_id}'


def _digest(token: str) -> str:
    # Chỉ lưu SHA-256 của token: lộ bộ nhớ store cũng không dùng lại được token.
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class SandboxSessionStore:
    """Kho phiên in-memory, an toàn luồng (Streamlit chạy mỗi phiên trên một thread)."""

    def __init__(self, ttl: timedelta = SESSION_TTL) -> None:
        self._ttl = ttl
        self._lock = threading.RLock()
        self._by_digest: dict[str, SessionRecord] = {}

    def create(self, actor: ActorContext, *, now: datetime | None = None) -> tuple[str, SessionRecord]:
        now = now or datetime.now(timezone.utc)
        token = secrets.token_urlsafe(32)
        rec = SessionRecord(session_id=secrets.token_hex(8), actor=actor, created_at=now, expires_at=now + self._ttl)
        with self._lock:
            self._by_digest[_digest(token)] = rec
        return token, rec

    def get(self, token: str | None, *, now: datetime | None = None) -> SessionRecord | None:
        if not token or not isinstance(token, str):
            return None
        now = now or datetime.now(timezone.utc)
        with self._lock:
            rec = self._by_digest.get(_digest(token))
            if rec is None or rec.revoked:
                return None
            if now >= rec.expires_at:
                del self._by_digest[_digest(token)]
                return None
            return rec

    def count_active(self, project_id: str, *, exclude_session_id: str | None = None,
                     now: datetime | None = None) -> int:
        """Số phiên còn hiệu lực đang làm việc trên project (để báo phạm vi ảnh hưởng của reset)."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            return sum(1 for r in self._by_digest.values()
                       if r.actor.project_id == project_id and not r.revoked and now < r.expires_at
                       and r.session_id != exclude_session_id)

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            rec = self._by_digest.pop(_digest(token), None)
            if rec is not None:
                rec.revoked = True
