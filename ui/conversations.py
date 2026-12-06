"""Lưu trữ HỘI THOẠI AI Workspace ở lớp ứng dụng (SQLite riêng: <data_dir>/ui_conversations.sqlite3).

Chỉ lưu metadata hội thoại + transcript HIỂN THỊ + liên kết hội thoại ↔ thread Agent đã có. KHÔNG đụng AgentState,
checkpoint LangGraph, store F06/F08 hay schema lõi; mở lại hội thoại chỉ ĐỌC lại (không chạy lại Agent, không tái thực
thi, không sao chép approval). Cô lập theo (owner = Plane member, project_id): mọi truy vấn đều lọc theo cả hai.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

TITLE_MAX = 60
_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS conversations (conversation_id TEXT PRIMARY KEY, owner TEXT NOT NULL, '
    'project_id TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)',
    'CREATE INDEX IF NOT EXISTS conversations_scope ON conversations (owner, project_id, updated_at)',
    'CREATE TABLE IF NOT EXISTS conversation_messages (conversation_id TEXT NOT NULL, seq INTEGER NOT NULL, '
    'message_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (conversation_id, seq))',
    'CREATE TABLE IF NOT EXISTS conversation_threads (conversation_id TEXT NOT NULL, thread_id TEXT NOT NULL, '
    'linked_at TEXT NOT NULL, PRIMARY KEY (conversation_id, thread_id))',
)


@dataclass(frozen=True)
class ConversationSummary:
    conversation_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int
    is_active: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class ConversationStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.persistent = self.path != ':memory:'
        if self.persistent:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._lock = threading.RLock()
        with self._lock, self._conn:
            if self.persistent:
                self._conn.execute('PRAGMA journal_mode=WAL')
            for stmt in _SCHEMA:
                self._conn.execute(stmt)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ hội thoại

    def create(self, owner: str, project_id: str, title: str = 'Cuộc trò chuyện mới') -> str:
        if not owner or not project_id:
            raise ValueError('owner và project_id phải lấy từ phiên server')
        cid = str(uuid.uuid4())
        now = _now()
        with self._lock, self._conn:
            self._conn.execute('INSERT INTO conversations VALUES (?,?,?,?,?,?)',
                               (cid, owner, project_id, title[:TITLE_MAX], now, now))
        return cid

    def owns(self, conversation_id: str | None, owner: str, project_id: str) -> bool:
        if not conversation_id:
            return False
        with self._lock:
            row = self._conn.execute('SELECT 1 FROM conversations WHERE conversation_id=? AND owner=? AND project_id=?',
                                     (conversation_id, owner, project_id)).fetchone()
        return row is not None

    def list(self, owner: str, project_id: str) -> list[ConversationSummary]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT c.conversation_id, c.title, c.created_at, c.updated_at, '
                '(SELECT COUNT(*) FROM conversation_messages m WHERE m.conversation_id=c.conversation_id) '
                'FROM conversations c WHERE c.owner=? AND c.project_id=? ORDER BY c.updated_at DESC',
                (owner, project_id)).fetchall()
        return [ConversationSummary(r[0], r[1], _dt(r[2]), _dt(r[3]), r[4]) for r in rows]

    def title(self, conversation_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute('SELECT title FROM conversations WHERE conversation_id=?',
                                     (conversation_id,)).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ tin nhắn + thread

    def messages(self, conversation_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute('SELECT message_json FROM conversation_messages WHERE conversation_id=? '
                                      'ORDER BY seq', (conversation_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def sync_messages(self, conversation_id: str, chat: list[dict]) -> None:
        """Ghi THÊM các tin nhắn mới của transcript hiển thị (append-only; không sửa/xóa tin đã lưu)."""
        with self._lock, self._conn:
            n = self._conn.execute('SELECT COUNT(*) FROM conversation_messages WHERE conversation_id=?',
                                   (conversation_id,)).fetchone()[0]
            now = _now()
            for seq, message in enumerate(chat[n:], start=n):
                self._conn.execute('INSERT INTO conversation_messages VALUES (?,?,?,?)',
                                   (conversation_id, seq, json.dumps(message, ensure_ascii=False, default=str), now))
            if len(chat) > n:
                first_user = next((m.get('content') for m in chat if m.get('role') == 'USER'), None)
                if n == 0 and first_user:
                    title = ' '.join(str(first_user).split())
                    title = title if len(title) <= TITLE_MAX else title[:TITLE_MAX - 1].rstrip() + '…'
                    self._conn.execute('UPDATE conversations SET title=? WHERE conversation_id=?',
                                       (title, conversation_id))
                self._conn.execute('UPDATE conversations SET updated_at=? WHERE conversation_id=?',
                                   (now, conversation_id))

    def link_thread(self, conversation_id: str, thread_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute('INSERT OR IGNORE INTO conversation_threads VALUES (?,?,?)',
                               (conversation_id, thread_id, _now()))

    def threads(self, conversation_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute('SELECT thread_id FROM conversation_threads WHERE conversation_id=? '
                                      'ORDER BY linked_at, thread_id', (conversation_id,)).fetchall()
        return [r[0] for r in rows]


__all__ = ['ConversationStore', 'ConversationSummary']
