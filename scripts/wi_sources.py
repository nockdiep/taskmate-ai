"""Đọc file nguồn WI-03 / WI-06 (.xlsx, .docx) chỉ bằng stdlib (zipfile + xml.etree).

CHỈ dùng trong script chuyển đổi dữ liệu eval, KHÔNG import ở runtime của ứng dụng.
"""
from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path

_NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
       'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
_M = '{%s}' % _NS['m']

SOURCES_DIR = Path(__file__).resolve().parents[1] / 'evals' / 'sources'
# Tên ASCII (khuyến nghị) trước, tên gốc nhóm gửi sau.
SCENARIO_XLSX = ('WI-06_scenario_dataset.xlsx', 'WI-06 – Scenario Dataset (MiniShop).xlsx')
WI03_XLSX = ('WI-03_du_lieu_gia_lap.xlsx', 'Dữ liệu giả lập.xlsx')
MEETING_DOCX = ('WI-06_bien_ban_hop_mau.docx', 'WI-06 – Biên bản họp mẫu (MiniShop, giả lập).docx')


def find_source(candidates: tuple[str, ...], directory: Path = SOURCES_DIR) -> Path:
    for name in candidates:
        p = directory / name
        if p.is_file():
            return p
    raise FileNotFoundError(f'Không thấy file nguồn nào trong {directory}: {list(candidates)}')


def _col_index(ref: str) -> int:
    n = 0
    for ch in re.match(r'[A-Z]+', ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx_sheet(path: Path, sheet: str) -> list[list[str]]:
    """Trả về các hàng (list chuỗi; ô trống = ''), giữ đúng vị trí cột. Số giữ dạng chuỗi gốc."""
    with zipfile.ZipFile(path) as z:
        shared: list[str] = []
        if 'xl/sharedStrings.xml' in z.namelist():
            for si in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', _NS):
                shared.append(''.join(t.text or '' for t in si.iter(_M + 't')))
        wb = ET.fromstring(z.read('xl/workbook.xml'))
        rels = {r.get('Id'): r.get('Target') for r in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        target = None
        for sh in wb.find('m:sheets', _NS):
            if sh.get('name') == sheet:
                t = rels[sh.get('{%s}id' % _NS['r'])].lstrip('/')
                target = t if t.startswith('xl/') else 'xl/' + t
        if target is None:
            raise KeyError(f'{path.name}: không có sheet "{sheet}"')
        rows: list[list[str]] = []
        for row in ET.fromstring(z.read(target)).iter(_M + 'row'):
            cells: dict[int, str] = {}
            for c in row.findall('m:c', _NS):
                kind, v, inline = c.get('t'), c.find('m:v', _NS), c.find('m:is', _NS)
                if kind == 's' and v is not None:
                    val = shared[int(v.text)]
                elif kind == 'inlineStr' and inline is not None:
                    val = ''.join(t.text or '' for t in inline.iter(_M + 't'))
                else:
                    val = v.text if v is not None and v.text is not None else ''
                cells[_col_index(c.get('r'))] = val
            if any(x.strip() for x in cells.values()):
                width = max(cells) + 1
                rows.append([cells.get(i, '') for i in range(width)])
        return rows


def sheet_records(path: Path, sheet: str, header_row: int = 0) -> list[dict[str, str]]:
    """Hàng → dict theo tên cột ở header_row (bỏ khoảng trắng hai đầu tên cột và giá trị)."""
    rows = read_xlsx_sheet(path, sheet)
    header = [h.strip() for h in rows[header_row]]
    out = []
    for r in rows[header_row + 1:]:
        rec = {h: (r[i].strip() if i < len(r) else '') for i, h in enumerate(header) if h}
        out.append(rec)
    return out


def excel_serial_to_date(serial: str | float) -> date:
    """Số ngày kiểu Excel (hệ 1900) → date. Phần thập phân (giờ) bị bỏ."""
    return date(1899, 12, 30) + timedelta(days=int(float(serial)))


def read_docx_blocks(path: Path) -> list[dict]:
    """Các khối cấp body theo thứ tự:
    {'kind': 'heading', 'level': n, 'text'} | {'kind': 'para', 'list': bool, 'text'} | {'kind': 'table', 'rows': [[ô]]}."""
    w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(path) as z:
        body = ET.fromstring(z.read('word/document.xml')).find(w + 'body')

    def text_of(el) -> str:
        return ''.join(t.text or '' for t in el.iter(w + 't'))

    blocks: list[dict] = []
    for el in body:
        if el.tag == w + 'p':
            ppr = el.find(w + 'pPr')
            style_el = ppr.find(w + 'pStyle') if ppr is not None else None
            style = style_el.get(w + 'val') if style_el is not None else ''
            text = text_of(el)
            m = re.fullmatch(r'Heading(\d)', style)
            if m:
                blocks.append({'kind': 'heading', 'level': int(m.group(1)), 'text': text})
            elif text.strip():
                blocks.append({'kind': 'para', 'list': ppr is not None and ppr.find(w + 'numPr') is not None,
                               'text': text})
        elif el.tag == w + 'tbl':
            rows = [[text_of(c).strip() for c in tr.findall(w + 'tc')] for tr in el.findall(w + 'tr')]
            blocks.append({'kind': 'table', 'rows': rows})
    return blocks


def read_docx_text(path: Path) -> str:
    """Văn bản thô của .docx: mỗi đoạn một dòng, ô bảng nối bằng ' | '."""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read('word/document.xml'))
    w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    lines = []
    for p in root.iter(w + 'p'):
        lines.append(''.join(t.text or '' for t in p.iter(w + 't')))
    return '\n'.join(lines)
