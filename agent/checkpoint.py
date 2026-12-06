"""Checkpointer cho LangGraph Agent (SPEC v7.2 §6.1: thread_id ổn định + SQLite checkpointer; docs/04 "state/checkpointer").

- Serializer dùng allowlist TƯỜNG MINH các kiểu được phép khôi phục từ checkpoint (langgraph-checkpoint 4.x cảnh
  báo sẽ chặn kiểu chưa đăng ký). Chỉ gồm model/enum của shared (WI-06) và agent (WI-09).
- Quyết định Leader: GIỮ schema mặc định của LangGraph SqliteSaver. Mapping với SPEC §13:
    SPEC "agent_checkpoints"  ↔  bảng `checkpoints` (snapshot state theo thread_id/checkpoint_id)
                                 + bảng `writes` (pending writes giữa các node) do langgraph-checkpoint-sqlite tạo.
  Đường dẫn file do backend truyền vào.
- Runner ghi checkpoint với durability='sync' (xem agent/runner.py).
"""
from __future__ import annotations

import enum
import inspect
import sqlite3
from pathlib import Path
from types import ModuleType

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel

import agent.f02
import agent.f05
import agent.hitl
import agent.ports
import agent.planning
import agent.routing
import agent.state
import shared.contracts
import shared.models

_MODULES: tuple[ModuleType, ...] = (shared.models, shared.contracts, agent.state, agent.f05, agent.f02, agent.hitl,
                                    agent.routing, agent.ports, agent.planning)


def checkpoint_allowlist() -> set[type]:
    allowed: set[type] = set()
    for mod in _MODULES:
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if obj.__module__ != mod.__name__:
                continue
            if issubclass(obj, (BaseModel, enum.Enum)):
                allowed.add(obj)
    return allowed


def make_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=checkpoint_allowlist())


def memory_checkpointer() -> InMemorySaver:
    return InMemorySaver(serde=make_serializer())


def open_sqlite_checkpointer(path: str | Path) -> SqliteSaver:
    """Mở SqliteSaver trên file `path` (tạo thư mục cha nếu cần). check_same_thread=False cho backend/Streamlit."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), check_same_thread=False)
    saver = SqliteSaver(conn, serde=make_serializer())
    saver.setup()
    return saver
