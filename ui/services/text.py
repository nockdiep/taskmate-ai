"""Chuẩn hóa tiếng Việt cho so khớp tên/từ khóa trong các service mock (không dùng cho hash)."""
from __future__ import annotations

import re
import unicodedata

_WORD = re.compile(r'[0-9a-z]+')
# Từ quá phổ biến, bỏ khi so khớp tiêu đề (tránh "tạo", "cho", "và" làm hai việc khác nhau thành trùng).
STOPWORDS = frozenset('va cho cua cac mot nhung voi trong the la de tao lam viec task ve tren duoi theo khi da'.split())


def fold(text: str | None) -> str:
    """Chữ thường, bỏ dấu, đ→d, gộp khoảng trắng."""
    if not text:
        return ''
    s = unicodedata.normalize('NFD', text.lower().replace('đ', 'd').replace('Đ', 'd'))
    s = ''.join(ch for ch in s if unicodedata.category(ch) != 'Mn')
    return ' '.join(s.split())


def tokens(text: str | None) -> list[str]:
    return _WORD.findall(fold(text))


def keywords(text: str | None) -> set[str]:
    return {t for t in tokens(text) if len(t) > 1 and t not in STOPWORDS}


def overlap(a: str | None, b: str | None) -> float:
    """Tỉ lệ từ khóa chung trên tập nhỏ hơn (0..1)."""
    ka, kb = keywords(a), keywords(b)
    if not ka or not kb:
        return 0.0
    return len(ka & kb) / min(len(ka), len(kb))
