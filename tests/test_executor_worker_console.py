"""F08 worker không chết vì UnicodeEncodeError trên console Windows (cp1252/cp437) khi in log tiếng Việt."""
from __future__ import annotations

import io

import pytest

from executor import watch_approved as worker

LINE = 'F08 worker đang chạy cho project — thực thi đề xuất "Xử lý lỗi thanh toán"'


@pytest.mark.parametrize('encoding', ['cp1252', 'cp437', 'ascii'])
def test_print_on_legacy_windows_console_no_longer_raises(encoding):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding)          # mặc định errors='strict' như console Windows
    with pytest.raises(UnicodeEncodeError):
        print(LINE, file=stream, flush=True)                   # tái hiện crash cũ
    raw.seek(0)
    raw.truncate()
    worker.safe_console(stream)
    print(LINE, file=stream, flush=True)                       # không còn ném lỗi
    out = raw.getvalue().decode(encoding)
    assert out.startswith('F08 worker') and '?' in out and stream.encoding == encoding   # encoding giữ nguyên


def test_utf8_console_output_is_unchanged_and_closed_stream_is_ignored():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding='utf-8')
    worker.safe_console(stream)
    print(LINE, file=stream, flush=True)
    assert raw.getvalue().decode('utf-8').strip() == LINE
    closed = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
    closed.close()
    worker.safe_console(closed, object())                      # không có reconfigure / đã đóng → bỏ qua, không lỗi
