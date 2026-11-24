"""Project-scoped progress reports and reviewed meeting minutes."""
from __future__ import annotations

import io
import os
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape

from shared.models import BUSINESS_TIMEZONE, Priority, WorkItemSummary
from ui.demo_backend.service import WorkItemsView

ReportKind = Literal['PROGRESS_REPORT', 'MEETING_MINUTES']
OPEN_GROUPS = frozenset({'backlog', 'unstarted', 'started'})
MAX_REPORT_TITLE = 200
MAX_REPORT_BODY = 200_000


@dataclass(frozen=True)
class ProjectReportDraft:
    report_kind: ReportKind
    title: str
    body: str
    project_id: str
    project_name: str
    author_id: str
    author_name: str
    source_provenance: str
    source_read_complete: bool
    source_item_count: int
    snapshot_at: datetime
    draft_id: str


@dataclass(frozen=True)
class ProjectReport:
    report_id: str
    report_kind: ReportKind
    title: str
    body: str
    project_id: str
    project_name: str
    author_id: str
    author_name: str
    source_provenance: str
    source_read_complete: bool
    source_item_count: int
    snapshot_at: datetime
    saved_at: datetime


class ReportError(ValueError):
    """Expected report validation error."""


class ReportStoreError(RuntimeError):
    """A project report could not be persisted or read."""


class ReportExportError(RuntimeError):
    """An export could not be generated with the configured local dependencies."""


def build_project_report_draft(
    view: WorkItemsView,
    *,
    report_kind: str,
    author_id: str,
    author_name: str,
    generated_at: datetime | None = None,
) -> ProjectReportDraft:
    if report_kind == 'PROGRESS_REPORT':
        kind: ReportKind = 'PROGRESS_REPORT'
    elif report_kind == 'MEETING_MINUTES':
        kind = 'MEETING_MINUTES'
    else:
        raise ReportError('Loại báo cáo không hợp lệ.')
    now = generated_at or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ReportError('Thời điểm tạo báo cáo phải có múi giờ.')

    actor = view.actor
    project_id = actor.project_id
    project_name = actor.project_name
    items = list(view.items)
    today = now.astimezone(BUSINESS_TIMEZONE).date()
    state_names = dict(view.states)
    open_items = [item for item in items if item.state_group in OPEN_GROUPS]
    unknown_state_items = [item for item in items if item.state_group is None]
    completed_count = sum(item.state_group == 'completed' for item in items)
    cancelled_count = sum(item.state_group == 'cancelled' for item in items)
    unassigned_open = [item for item in open_items if not item.assignee_ids]
    overdue = sorted((item for item in open_items if item.due_date and item.due_date < today),
                     key=lambda item: (item.due_date, item.title))
    due_today = [item for item in open_items if item.due_date == today]
    due_soon = sorted((item for item in open_items
                       if item.due_date and today < item.due_date <= today + timedelta(days=7)),
                      key=lambda item: (item.due_date, item.title))

    state_counts: dict[str, int] = {}
    cycle_names = dict(view.cycles)
    cycle_counts: dict[str, int] = {}
    priority_counts: dict[str, int] = {}
    for item in items:
        label = state_names.get(item.state_id or '', 'Chưa xác định trạng thái')
        state_counts[label] = state_counts.get(label, 0) + 1
        cycle = cycle_names.get(item.cycle_id or '', 'Chưa xếp Cycle')
        cycle_counts[cycle] = cycle_counts.get(cycle, 0) + 1
        priority = 'Chưa đặt' if item.priority in (None, Priority.NONE) else item.priority.value
        priority_counts[priority] = priority_counts.get(priority, 0) + 1

    member_open_counts: dict[str, int] = {}
    for item in open_items:
        for member_id in item.assignee_ids:
            member_open_counts[member_id] = member_open_counts.get(member_id, 0) + 1
    member_name_counts: dict[str, int] = {}
    for member_id in member_open_counts:
        name = view.members.get(member_id, f'Member {member_id}')
        member_name_counts[name] = member_name_counts.get(name, 0) + 1

    lines = [
        f'**Dự án:** {project_name} (`{project_id}`)',
        f'**Loại tài liệu:** {"Báo cáo tiến độ" if kind == "PROGRESS_REPORT" else "Biên bản rà soát tiến độ"}',
        f'**Người lập:** {author_name}',
        f'**Ngày lập:** {now.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
        f'({BUSINESS_TIMEZONE.key})',
        f'**Nguồn dữ liệu:** {view.provenance or "Plane READ"}',
        f'**Work Items đọc được:** {len(items)}; '
        f'**đọc đầy đủ:** {"Có" if view.read_complete else "Không — chỉ là một phần dữ liệu đọc được"}',
        '',
        '## 1. Tóm tắt tình hình',
        f'- Tổng số Work Items đọc được: {len(items)}.',
        f'- Đang mở và có nhóm trạng thái xác định: {len(open_items)}.',
        f'- Đã hoàn thành: {completed_count}; đã hủy: {cancelled_count}.',
        f'- Chưa phân loại được nhóm trạng thái: {len(unknown_state_items)}.',
        f'- Chưa giao người phụ trách trong nhóm đang mở: {len(unassigned_open)}.',
        f'- Quá hạn: {len(overdue)}; đến hạn hôm nay: {len(due_today)}; đến hạn trong 7 ngày tới: {len(due_soon)}.',
        '',
        '## 2. Phân bố theo trạng thái Plane',
    ]
    lines.extend([f'- {name}: {count}.' for name, count in sorted(state_counts.items())]
                 or ['- Không có trạng thái để thống kê.'])
    lines.extend(['', '### Phân bố theo Cycle'])
    lines.extend([f'- {name}: {count}.' for name, count in sorted(cycle_counts.items())]
                 or ['- Không có dữ liệu Cycle để thống kê.'])
    lines.extend(['', '### Phân bố theo mức ưu tiên'])
    lines.extend([f'- {name}: {count}.' for name, count in sorted(priority_counts.items())]
                 or ['- Không có dữ liệu ưu tiên để thống kê.'])
    lines.extend(['', '## 3. Hạng mục cần theo dõi'])
    if overdue:
        lines.append('**Quá hạn:**')
        lines.extend(_item_lines(overdue))
    if due_today:
        lines.append('**Đến hạn hôm nay:**')
        lines.extend(_item_lines(due_today))
    if due_soon:
        lines.append('**Đến hạn trong 7 ngày tới:**')
        lines.extend(_item_lines(due_soon))
    if unassigned_open:
        lines.append('**Chưa có người phụ trách:**')
        lines.extend(_item_lines(unassigned_open))
    if not (overdue or due_today or due_soon or unassigned_open):
        lines.append('- Không có hạng mục thuộc các nhóm cần theo dõi trên trong dữ liệu đã đọc.')

    lines.extend(['', '## 4. Workload theo người phụ trách'])
    if member_open_counts:
        workload_rows = []
        for member_id, count in member_open_counts.items():
            name = view.members.get(member_id, f'Member {member_id}')
            label = f'{name} (`{member_id}`)' if member_name_counts[name] > 1 else name
            workload_rows.append((label, count))
        lines.extend([f'- {name}: {count} Work Items đang mở.' for name, count
                      in sorted(workload_rows, key=lambda pair: (-pair[1], pair[0]))])
    else:
        lines.append('- Không đủ dữ liệu để thống kê Workload theo người phụ trách.')
    lines.append('- Số lượng Work Items không phản ánh độ phức tạp hay năng lực còn lại của từng người.')

    lines.extend(['', '## 5. Gợi ý để người dùng xem xét'])
    suggestions = _suggestions(overdue, due_today, due_soon, unassigned_open, view.read_complete,
                               unknown_state_items)
    lines.extend(f'- {suggestion}' for suggestion in suggestions)
    lines.append('- Các gợi ý trên chỉ để thảo luận, chưa phải quyết định hay task đã được duyệt.')
    if kind == 'MEETING_MINUTES':
        lines.extend([
            '',
            '## 6. Thông tin cuộc họp',
            '- Thời gian: [Người dùng bổ sung]',
            '- Người tham dự: [Người dùng bổ sung]',
            '- Nội dung trao đổi thực tế: [Người dùng bổ sung]',
            '- Quyết định đã thống nhất: [Chỉ ghi quyết định đã được xác nhận trong cuộc họp]',
            '- Đầu việc đã thống nhất: [Chỉ ghi việc đã được xác nhận; nêu người phụ trách và hạn nếu có]',
            '',
            '## 7. Nguồn và giới hạn',
        ])
    else:
        lines.extend(['', '## 6. Nguồn và giới hạn'])
    lines.extend([
        f'- Thời điểm đọc danh sách Work Items: {view.fetched_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
        f'({BUSINESS_TIMEZONE.key}).',
        '- Gợi ý trong tài liệu là nội dung để thảo luận, không phải quyết định hay task đã được duyệt.',
        '- Tài liệu này được tạo từ trạng thái Plane; không tự ghi nhận người tham dự, nội dung hội thoại hoặc quyết định cuộc họp.',
    ])
    if not view.read_complete:
        lines.append('- CẢNH BÁO: ít nhất một nguồn đọc chưa đầy đủ; số liệu và nhận định chỉ áp dụng cho dữ liệu đã đọc được.')
    if unknown_state_items:
        lines.append('- CẢNH BÁO: một số Work Items không có nhóm trạng thái; không thể xác định chắc chắn chúng đang mở hay đã đóng.')

    return ProjectReportDraft(
        report_kind=kind,
        title=f'{"Báo cáo tiến độ" if kind == "PROGRESS_REPORT" else "Biên bản rà soát tiến độ"} - {project_name}',
        body='\n'.join(lines),
        project_id=project_id,
        project_name=project_name,
        author_id=author_id,
        author_name=author_name,
        source_provenance=view.provenance or 'Plane READ',
        source_read_complete=bool(view.read_complete),
        source_item_count=len(items),
        snapshot_at=view.fetched_at,
        draft_id=str(uuid.uuid4()),
    )


def _item_lines(items: list[WorkItemSummary], limit: int = 20) -> list[str]:
    result = []
    for item in items[:limit]:
        due = f', hạn {item.due_date.isoformat()}' if item.due_date else ''
        assignee = ', chưa giao' if not item.assignee_ids else ''
        state = f', trạng thái {item.state_group}' if item.state_group else ''
        result.append(f'- {item.title} (`{item.work_item_id}`{due}{assignee}{state}).')
    if len(items) > limit:
        result.append(f'- Còn {len(items) - limit} hạng mục tương tự chưa liệt kê.')
    return result


def _suggestions(overdue: list[WorkItemSummary], due_today: list[WorkItemSummary],
                 due_soon: list[WorkItemSummary], unassigned_open: list[WorkItemSummary],
                 read_complete: bool, unknown_state_items: list[WorkItemSummary]) -> list[str]:
    suggestions = []
    if overdue:
        suggestions.append(f'Rà soát {len(overdue)} việc quá hạn, xác nhận blocker và điều chỉnh kế hoạch nếu cần.')
    if due_today or due_soon:
        suggestions.append(f'Xác nhận tiến độ và người phụ trách cho {len(due_today) + len(due_soon)} việc đến hạn.')
    if unassigned_open:
        suggestions.append(f'Phân công người phụ trách cho {len(unassigned_open)} việc đang mở chưa được giao.')
    if unknown_state_items:
        suggestions.append('Kiểm tra trạng thái của các việc chưa có nhóm trạng thái để tránh đánh giá sai tiến độ.')
    if not read_complete:
        suggestions.append('Đọc lại/đối soát dữ liệu Plane trước khi chốt báo cáo vì lần đọc hiện tại chưa đầy đủ.')
    if not suggestions:
        suggestions.append('Không thấy cảnh báo theo các quy tắc thống kê này; vẫn cần người phụ trách xác nhận rủi ro và quyết định.')
    return suggestions


class ProjectReportStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()) as conn:
                with conn:
                    conn.execute('''
                    CREATE TABLE IF NOT EXISTS project_reports (
                        report_id TEXT PRIMARY KEY,
                        project_id TEXT NOT NULL,
                        report_kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        body TEXT NOT NULL,
                        project_name TEXT NOT NULL,
                        author_id TEXT NOT NULL,
                        author_name TEXT NOT NULL,
                        source_provenance TEXT NOT NULL,
                        source_read_complete INTEGER NOT NULL CHECK (source_read_complete IN (0, 1)),
                        source_item_count INTEGER NOT NULL CHECK (source_item_count >= 0),
                        snapshot_at TEXT NOT NULL,
                        saved_at TEXT NOT NULL
                    )
                    ''')
                    conn.execute('CREATE INDEX IF NOT EXISTS idx_project_reports_project_saved '
                                 'ON project_reports(project_id, saved_at DESC)')
        except sqlite3.Error as exc:
            raise ReportStoreError('Không khởi tạo được kho báo cáo SQLite.') from exc

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def save(self, draft: ProjectReportDraft, *, title: str, body: str, confirmed: bool) -> ProjectReport:
        if confirmed is not True:
            raise ReportError('Cần xác nhận duyệt nội dung trước khi lưu.')
        if not isinstance(title, str) or not isinstance(body, str):
            raise ReportError('Tiêu đề và nội dung phải là văn bản.')
        title, body = title.strip(), body.strip()
        if not title or len(title) > MAX_REPORT_TITLE:
            raise ReportError(f'Tiêu đề phải có từ 1 đến {MAX_REPORT_TITLE} ký tự.')
        if not body or len(body) > MAX_REPORT_BODY:
            raise ReportError(f'Nội dung phải có từ 1 đến {MAX_REPORT_BODY} ký tự.')
        if draft.report_kind not in ('PROGRESS_REPORT', 'MEETING_MINUTES'):
            raise ReportError('Loại báo cáo không hợp lệ.')
        if draft.snapshot_at.tzinfo is None or draft.snapshot_at.utcoffset() is None:
            raise ReportError('Thời điểm dữ liệu nguồn không hợp lệ.')

        report = ProjectReport(
            report_id=str(uuid.uuid4()),
            report_kind=draft.report_kind,
            title=title,
            body=body,
            project_id=draft.project_id,
            project_name=draft.project_name,
            author_id=draft.author_id,
            author_name=draft.author_name,
            source_provenance=draft.source_provenance,
            source_read_complete=draft.source_read_complete,
            source_item_count=draft.source_item_count,
            snapshot_at=draft.snapshot_at,
            saved_at=datetime.now(timezone.utc),
        )
        try:
            with closing(self._connect()) as conn:
                with conn:
                    conn.execute(
                        '''INSERT INTO project_reports (
                           report_id, project_id, report_kind, title, body, project_name, author_id, author_name,
                           source_provenance, source_read_complete, source_item_count, snapshot_at, saved_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (report.report_id, report.project_id, report.report_kind, report.title, report.body,
                         report.project_name, report.author_id, report.author_name, report.source_provenance,
                         int(report.source_read_complete), report.source_item_count, _iso(report.snapshot_at),
                         _iso(report.saved_at)),
                    )
        except sqlite3.Error as exc:
            raise ReportStoreError('Không lưu được báo cáo vào SQLite.') from exc
        return report

    def get_for_project(self, report_id: str, project_id: str) -> ProjectReport | None:
        try:
            with closing(self._connect()) as conn:
                row = conn.execute('SELECT * FROM project_reports WHERE report_id = ? AND project_id = ?',
                                   (report_id, project_id)).fetchone()
        except sqlite3.Error as exc:
            raise ReportStoreError('Không đọc được báo cáo đã lưu.') from exc
        return _record(row) if row else None

    def list_for_project(self, project_id: str, *, limit: int = 100) -> list[ProjectReport]:
        if not 1 <= limit <= 500:
            raise ReportError('Giới hạn danh sách báo cáo không hợp lệ.')
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute('SELECT * FROM project_reports WHERE project_id = ? '
                                    'ORDER BY saved_at DESC LIMIT ?', (project_id, limit)).fetchall()
        except sqlite3.Error as exc:
            raise ReportStoreError('Không đọc được danh sách báo cáo.') from exc
        return [_record(row) for row in rows]


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _record(row: sqlite3.Row) -> ProjectReport:
    return ProjectReport(
        report_id=row['report_id'],
        report_kind=row['report_kind'],
        title=row['title'],
        body=row['body'],
        project_id=row['project_id'],
        project_name=row['project_name'],
        author_id=row['author_id'],
        author_name=row['author_name'],
        source_provenance=row['source_provenance'],
        source_read_complete=bool(row['source_read_complete']),
        source_item_count=int(row['source_item_count']),
        snapshot_at=datetime.fromisoformat(row['snapshot_at']),
        saved_at=datetime.fromisoformat(row['saved_at']),
    )


def export_docx(report: ProjectReport) -> bytes:
    try:
        from docx import Document
        from docx.shared import Inches, Pt
    except ImportError as exc:
        raise ReportExportError('Thiếu python-docx; cài ui/requirements.txt để xuất DOCX.') from exc

    document = Document()
    section = document.sections[0]
    section.top_margin = Inches(0.7)
    section.bottom_margin = Inches(0.7)
    normal = document.styles['Normal']
    normal.font.name = 'Arial'
    normal.font.size = Pt(10)
    document.add_heading(report.title, level=0)
    document.add_paragraph(f'Dự án: {report.project_name} ({report.project_id})')
    document.add_paragraph(f'Người xác nhận lưu: {report.author_name}')
    document.add_paragraph(f'Nguồn: {report.source_provenance}; Work Items đọc được: {report.source_item_count}; '
                           f'đọc đầy đủ: {"Có" if report.source_read_complete else "Không"}')
    document.add_paragraph(f'Đọc dữ liệu lúc: {report.snapshot_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
                           f'({BUSINESS_TIMEZONE.key}); lưu lúc: '
                           f'{report.saved_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
                           f'({BUSINESS_TIMEZONE.key})')
    _append_docx_body(document, report.body)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _append_docx_body(document, body: str) -> None:
    for line in body.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith('### '):
            document.add_heading(_plain(text[4:]), level=2)
        elif text.startswith('## '):
            document.add_heading(_plain(text[3:]), level=1)
        elif text.startswith('# '):
            document.add_heading(_plain(text[2:]), level=0)
        elif text.startswith('- '):
            document.add_paragraph(_plain(text[2:]), style='List Bullet')
        elif text.startswith('> '):
            document.add_paragraph(_plain(text[2:]), style='Quote')
        else:
            document.add_paragraph(_plain(text))


def _plain(text: str) -> str:
    return text.replace('**', '').replace('`', '')


def export_pdf(report: ProjectReport) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError as exc:
        raise ReportExportError('Thiếu reportlab; cài ui/requirements.txt để xuất PDF.') from exc

    regular_path, bold_path = _unicode_fonts()
    regular_name, bold_name = 'TaskMateReportUnicode', 'TaskMateReportUnicodeBold'
    try:
        if regular_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(regular_name, str(regular_path)))
        if bold_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(bold_name, str(bold_path or regular_path)))
    except Exception as exc:
        raise ReportExportError('Không nạp được font Unicode để xuất PDF tiếng Việt.') from exc

    styles = getSampleStyleSheet()
    body_style = ParagraphStyle('TaskMateBody', parent=styles['BodyText'], fontName=regular_name,
                                fontSize=9, leading=13, alignment=TA_LEFT, spaceAfter=5)
    heading_style = ParagraphStyle('TaskMateHeading', parent=styles['Heading2'], fontName=bold_name,
                                   fontSize=13, leading=17, textColor=colors.HexColor('#17324D'),
                                   spaceBefore=10, spaceAfter=5)
    title_style = ParagraphStyle('TaskMateTitle', parent=styles['Title'], fontName=bold_name,
                                 fontSize=20, leading=25, textColor=colors.HexColor('#17324D'), spaceAfter=12)
    story = [Paragraph(_pdf_markup(report.title), title_style),
             Paragraph(_pdf_markup(f'Dự án: {report.project_name} ({report.project_id})'), body_style),
             Paragraph(_pdf_markup(f'Người xác nhận lưu: {report.author_name}'), body_style),
             Paragraph(_pdf_markup(
                 f'Nguồn: {report.source_provenance}; Work Items đọc được: {report.source_item_count}; '
                 f'đọc đầy đủ: {"Có" if report.source_read_complete else "Không"}'), body_style),
             Paragraph(_pdf_markup(
                 f'Đọc dữ liệu lúc: {report.snapshot_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
                 f'({BUSINESS_TIMEZONE.key}); lưu lúc: '
                 f'{report.saved_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")} '
                 f'({BUSINESS_TIMEZONE.key})'), body_style),
             Spacer(1, 8)]
    for line in report.body.splitlines():
        text = line.strip()
        if not text:
            story.append(Spacer(1, 3))
        elif text.startswith('## '):
            story.append(Paragraph(_pdf_markup(text[3:]), heading_style))
        elif text.startswith('# '):
            story.append(Paragraph(_pdf_markup(text[2:]), title_style))
        elif text.startswith('- '):
            story.append(Paragraph('&#8226;&nbsp; ' + _pdf_markup(text[2:]), body_style))
        elif text.startswith('> '):
            story.append(Paragraph(_pdf_markup(text[2:]), body_style))
        else:
            story.append(Paragraph(_pdf_markup(text), body_style))

    output = io.BytesIO()
    def add_footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(regular_name, 8)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawString(40, 24, report.project_name)
        canvas.drawRightString(A4[0] - 40, 24, f'Trang {doc.page}')
        canvas.restoreState()
    try:
        SimpleDocTemplate(output, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=42,
                          bottomMargin=42, title=report.title, author=report.author_name).build(
                              story, onFirstPage=add_footer, onLaterPages=add_footer)
    except ReportExportError:
        raise
    except Exception as exc:
        raise ReportExportError('Không tạo được file PDF từ nội dung báo cáo.') from exc
    return output.getvalue()


def _pdf_markup(text: str) -> str:
    escaped = escape(_plain(text)).replace('\n', '<br/>')
    return escaped


def _unicode_fonts() -> tuple[Path, Path | None]:
    explicit = os.getenv('TASKMATE_REPORT_UNICODE_FONT')
    if explicit and Path(explicit).is_file():
        candidate = Path(explicit)
        return candidate, _bold_font_for(candidate)
    windows = Path(os.getenv('WINDIR', r'C:\Windows')) / 'Fonts'
    candidates = [
        windows / 'arial.ttf',
        windows / 'segoeui.ttf',
        Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
        Path('/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf'),
        Path('/Library/Fonts/Arial.ttf'),
    ]
    regular = next((path for path in candidates if path.is_file()), None)
    if regular is None:
        raise ReportExportError('Không tìm thấy font Unicode; đặt TASKMATE_REPORT_UNICODE_FONT tới file TTF phù hợp.')
    return regular, _bold_font_for(regular)


def _bold_font_for(regular: Path) -> Path | None:
    names = {
        'arial.ttf': 'arialbd.ttf',
        'segoeui.ttf': 'segoeuib.ttf',
        'dejavusans.ttf': 'DejaVuSans-Bold.ttf',
        'liberationsans-regular.ttf': 'LiberationSans-Bold.ttf',
    }
    bold_name = names.get(regular.name.lower())
    if not bold_name:
        return None
    bold = regular.with_name(bold_name)
    return bold if bold.is_file() else None


def report_filename(report: ProjectReport, suffix: str) -> str:
    slug = unicodedata.normalize('NFKD', report.title).encode('ascii', 'ignore').decode('ascii').lower()
    slug = re.sub(r'[^a-z0-9]+', '-', slug).strip('-')[:60] or 'taskmate-report'
    return f'{slug}-{report.report_id[:8]}.{suffix}'


__all__ = [
    'ProjectReport',
    'ProjectReportDraft',
    'ProjectReportStore',
    'ReportError',
    'ReportExportError',
    'ReportStoreError',
    'build_project_report_draft',
    'export_docx',
    'export_pdf',
    'report_filename',
]
