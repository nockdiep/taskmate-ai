"""WI-04: MỘT LiveIndex F03 cho mỗi thư mục index trong một runtime (Agent reactive + Agent nền dùng chung).

Trước đây `f03_factory_from_env()` được gọi hai lần (Agent reactive và Agent nền), mỗi lần dựng một `LiveIndex` riêng
trên CÙNG `index_dir` → hai embedder (hai lần tải model) và hai worker nền, trái bất biến "một worker / LiveIndex"
của f03.index_sync. Ghi SQLite vẫn an toàn vì khóa theo (db, project) và Chroma client đã dùng chung ở cấp module.

Chỉ chia sẻ INDEX (dữ liệu đã băm theo project/member, mọi truy xuất vẫn lọc project + đối chiếu hash Plane hiện tại).
Không chia sẻ: F03RecommenderAdapter (cache Plane theo run+actor, chẩn đoán), session, actor, recommendation state.

- get(): lazy, thread-safe — tạo trong khóa nên nhiều luồng gọi đồng thời chỉ dựng một instance; warm_up() chỉ ở lần
  tạo đầu (single-flight như trước).
- close(): chặn get() mới, chờ worker nền (có timeout), bỏ tham chiếu. Idempotent.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable


class SharedLiveIndex:
    def __init__(self, factory: Callable[..., Any] | None = None):
        self._factory = factory
        self._lock = threading.Lock()
        self._items: dict[tuple[str, bool], Any] = {}
        self._closed = False
        self.created = 0                       # số LiveIndex đã dựng (chẩn đoán / test)

    @staticmethod
    def key(index_dir: str | Path, semantic: bool) -> tuple[str, bool]:
        return str(Path(index_dir).resolve()), bool(semantic)

    def get(self, index_dir: str | Path, *, semantic: bool = True) -> Any:
        k = self.key(index_dir, semantic)
        with self._lock:
            if self._closed:
                raise RuntimeError('F03_INDEX_CLOSED')
            index = self._items.get(k)
            if index is not None:
                return index
            if self._factory is None:
                from f03.index_sync import LiveIndex
                self._factory = LiveIndex
            index = self._factory(index_dir, semantic=semantic)
            self._items[k] = index
            self.created += 1
        index.warm_up()                         # ngoài khóa: chỉ khởi động worker nền (single-flight trong LiveIndex)
        return index

    def close(self, timeout: float = 5.0) -> bool:
        """True nếu mọi worker nền đã dừng trong timeout. Worker là daemon: không chặn thoát process."""
        with self._lock:
            if self._closed:
                return True
            self._closed = True
            items, self._items = list(self._items.values()), {}
        stopped = True
        for index in items:
            wait = getattr(index, 'wait_background', None)
            if callable(wait) and not wait(timeout):
                stopped = False
        return stopped

    @property
    def closed(self) -> bool:
        return self._closed


__all__ = ['SharedLiveIndex']
