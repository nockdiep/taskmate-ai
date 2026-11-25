"""Design tokens + CSS toàn cục (inject một lần ở đầu app bằng st.markdown).

Thứ tự: CSS component cũ (ui/views/theme.py, cho các khối HTML hiện có) → CSS theme mới (ghi đè font, cỡ chữ, màu,
KPI, nút, sidebar). Không dùng .streamlit/config.toml ở gốc repo.
"""
from __future__ import annotations

import re

import streamlit as st

# ----------------------------------------------------------------------------- tokens

FONT_URL = 'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&subset=vietnamese&display=swap'
FONT_STACK = "'Inter', system-ui, sans-serif"

FONT_SIZE = {
    'page_title': ('28px', '36px'), 'section_title': ('20px', '28px'), 'card_title': ('17px', '24px'),
    'kpi': ('32px', '40px'), 'body': ('16px', '24px'), 'caption': ('14px', '20px'), 'min': '13px',
}

COLOR = {
    'page_bg': '#F8FAFC', 'card_bg': '#FFFFFF', 'border': '#E2E8F0', 'border_strong': '#CBD5E1',
    'text': '#0F172A', 'text_muted': '#64748B', 'text_body': '#334155', 'kpi_label': '#475569',
    'primary': '#2563EB', 'primary_hover': '#1D4ED8',
    'sidebar_bg': '#1E3A8A', 'sidebar_text': '#FFFFFF', 'sidebar_group': '#BFDBFE',
    'sidebar_divider': 'rgba(255,255,255,0.15)', 'sidebar_hover': 'rgba(255,255,255,0.10)',
    'sidebar_active_bg': '#DBEAFE', 'sidebar_active_text': '#1E3A8A',
}

# Màu ngữ nghĩa (nền, chữ) — dùng thống nhất cho mọi trạng thái.
TONE = {
    'primary': ('#DBEAFE', '#1D4ED8'),
    'success': ('#DCFCE7', '#166534'),
    'warning': ('#FEF3C7', '#92400E'),
    'danger': ('#FEE2E2', '#B91C1C'),
    'neutral': ('#F1F5F9', '#334155'),
}

RADIUS = {'card': '12px', 'button': '8px'}
SPACE = {'xs': '8px', 'sm': '16px', 'md': '24px', 'lg': '32px'}
MIN_REM = 0.875   # 13.1px với cỡ chữ gốc 15px của Streamlit
SIDEBAR_WIDTH = '264px'
CONTENT_MAX_WIDTH = '1320px'
BUTTON_MIN_HEIGHT = '44px'

_C, _F = COLOR, FONT_SIZE


def _css() -> str:
    return f"""
@import url('{FONT_URL}');
:root {{
  --tm-font: {FONT_STACK};
  --tm-primary: {_C['primary']}; --tm-primary-hover: {_C['primary_hover']};
  --tm-text: {_C['text']}; --tm-text-muted: {_C['text_muted']}; --tm-text-body: {_C['text_body']};
  --tm-border: {_C['border']}; --tm-card: {_C['card_bg']}; --tm-page: {_C['page_bg']};
}}

/* ---------- nền & khung nội dung ---------- */
.stApp, [data-testid="stAppViewContainer"] {{ background: {_C['page_bg']} !important; }}
.stApp {{ font-family: var(--tm-font); font-size: {_F['body'][0]}; line-height: {_F['body'][1]}; color: {_C['text_body']}; }}
.stApp :is(p, li, label, input, textarea, td, th, dt, dd, h1, h2, h3, h4, h5, button) {{ font-family: var(--tm-font); }}
[data-testid="stMainBlockContainer"] {{ max-width: {CONTENT_MAX_WIDTH}; margin: 0 auto;
  padding: {SPACE['lg']} {SPACE['lg']} 48px {SPACE['lg']} !important; }}
.stApp p, .stApp li, .stApp [data-testid="stMarkdownContainer"] p {{ font-size: {_F['body'][0]}; color: {_C['text_body']};
  line-height: {_F['body'][1]}; }}
.stApp :is(p, li, label, input, textarea, td, th, dt, dd, span, small, button) {{ font-size: max(13px, 1em); }}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {{ font-size: {_F['caption'][0]} !important;
  color: {_C['text_muted']} !important; }}
.stApp label p {{ font-size: 15px !important; color: {_C['text_body']} !important; font-weight: 500; }}

/* ---------- typography ---------- */
h1 {{ font-size: {_F['page_title'][0]} !important; line-height: {_F['page_title'][1]} !important; font-weight: 600 !important;
  color: {_C['text']} !important; letter-spacing: -0.01em; }}
h2 {{ font-size: {_F['section_title'][0]} !important; line-height: {_F['section_title'][1]} !important; font-weight: 600 !important;
  color: {_C['text']} !important; }}
h3 {{ font-size: {_F['section_title'][0]} !important; line-height: {_F['section_title'][1]} !important; font-weight: 600 !important; }}
h4 {{ font-size: {_F['card_title'][0]} !important; line-height: {_F['card_title'][1]} !important; font-weight: 600 !important; }}
.tm-subtitle, .tm-page-sub {{ font-size: {_F['body'][0]} !important; color: {_C['text_muted']} !important; }}
.tm-card-title {{ font-size: {_F['card_title'][0]} !important; font-weight: 600 !important; color: {_C['text']} !important; }}
.tm-card-sub, .tm-cell-muted, .tm-kpi__meta, .tm-stat__meta, .tm-attn__sub, .tm-tl-meta, .tm-feed__time,
.tm-proj__sub, .tm-legend__pct, .tm-chart-legend {{ font-size: {_F['caption'][0]} !important; color: {_C['text_muted']} !important; }}
.tm-badge {{ font-size: {_F['min']} !important; }}
table.tm-table {{ font-size: {_F['body'][0]} !important; }}
table.tm-table thead th {{ font-size: {_F['caption'][0]} !important; }}

/* ---------- thẻ ---------- */
[class*="st-key-tmcard"], [class*="st-key-tm_section"] {{ background: {_C['card_bg']} !important;
  border: 1px solid {_C['border']} !important; border-radius: {RADIUS['card']} !important;
  box-shadow: none !important; padding: {SPACE['md']} !important; }}
/* KPI: nền trắng, viền 1px, không hình khối trang trí. */
.tm-stat, .tm-kpi, .tm-kpi2 {{ background: {_C['card_bg']} !important; border: 1px solid {_C['border']} !important;
  border-radius: {RADIUS['card']} !important; box-shadow: none !important; }}
.tm-stat::after {{ display: none !important; }}
.tm-stat__label, .tm-kpi__head, .tm-kpi2__label {{ font-size: 15px !important; color: {_C['kpi_label']} !important;
  font-weight: 500 !important; }}
.tm-stat__value, .tm-kpi__value, .tm-kpi2__value {{ font-size: {_F['kpi'][0]} !important; line-height: {_F['kpi'][1]} !important;
  font-weight: 600 !important; color: {_C['text']} !important; }}
.tm-kpi2 {{ padding: 20px {SPACE['md']}; min-height: 132px; }}
.tm-kpi2__head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.tm-kpi2__value {{ margin-top: 8px; }}
.tm-kpi2__value--danger {{ color: #B91C1C !important; }}
.tm-kpi2__hint {{ font-size: {_F['caption'][0]}; color: {_C['text_muted']}; margin-top: 4px; }}

/* ---------- badge ngữ nghĩa ---------- */
.tm-sbadge {{ display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px; border-radius: 999px;
  font-size: 14px; font-weight: 500; line-height: 22px; white-space: nowrap; }}
{''.join(f'.tm-sbadge--{k} {{ background: {bg}; color: {fg}; }}' for k, (bg, fg) in TONE.items())}

/* Đồng bộ các badge/note/bước trạng thái cũ với cùng bộ màu ngữ nghĩa. */
.tm-badge--blue, .tm-badge--indigo, .tm-badge--violet {{
  background: #DBEAFE !important; color: #1D4ED8 !important; }}
.tm-badge--orange {{ background: #FEF3C7 !important; color: #92400E !important; }}
.tm-badge--green {{ background: #DCFCE7 !important; color: #166534 !important; }}
.tm-badge--red {{ background: #FEE2E2 !important; color: #B91C1C !important; }}
.tm-badge--gray {{ background: #F1F5F9 !important; color: #334155 !important; }}
.tm-note--info {{ background: #DBEAFE !important; color: #1D4ED8 !important; }}
.tm-note--warn, .tm-step--wait {{ background: #FEF3C7 !important; color: #92400E !important; }}
.tm-note--error, .tm-step--fail, .tm-ms__dot--late {{
  background: #FEE2E2 !important; color: #B91C1C !important; }}
.tm-note--ok, .tm-step--done, .tm-ms__dot--done {{
  background: #DCFCE7 !important; border-color: #DCFCE7 !important; color: #166534 !important; }}
.tm-step--skip {{ background: #F1F5F9 !important; color: #334155 !important; }}
.tm-due-card-title {{ font-size: 20px; line-height: 28px; font-weight: 600; color: #0F172A; }}
.tm-due-card-sub {{ font-size: 14px; line-height: 20px; color: #64748B; margin: 4px 0 12px; }}
.tm-due-assignee {{ font-size: 14px; line-height: 20px; color: #64748B; }}
.tm-due-label {{ display: flex; justify-content: flex-end; align-items: center; gap: 7px; white-space: nowrap; }}
.tm-due-label > span {{ width: 8px; height: 8px; border-radius: 50%; flex: none; }}
.tm-due-label > b {{ font-size: 14px; line-height: 20px; font-weight: 700; }}
.st-key-tmcard_tm_upcoming_due [data-testid="stBaseButton-tertiary"] {{
  min-height: 28px !important; padding: 2px 0 !important; background: transparent !important;
  border: 0 !important; box-shadow: none !important; justify-content: flex-start !important; }}
.st-key-tmcard_tm_upcoming_due [data-testid="stBaseButton-tertiary"] p {{
  font-size: 16px !important; line-height: 22px !important; font-weight: 500 !important;
  color: #334155 !important; text-align: left !important; white-space: normal !important; }}
.tm-overdue-date {{ color: #B91C1C !important; font-weight: 600; white-space: nowrap; }}
.tm-work-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; }}
.st-key-tm_work_items_table .tm-table-wrap {{ overflow-x: auto; overscroll-behavior-x: contain; }}
.st-key-tm_work_items_table table.tm-table {{ min-width: 920px; }}

/* ---------- thanh trạng thái chồng ---------- */
.tm-sbar {{ display: flex; height: 12px; border-radius: 999px; overflow: hidden; background: #F1F5F9; gap: 2px; }}
.tm-sbar > span {{ display: block; height: 100%; }}
.tm-sbar-legend {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px 16px; margin-top: 16px; }}
.tm-sbar-legend__label {{ display: flex; align-items: center; gap: 8px; font-size: 15px; color: {_C['text_body']}; }}
.tm-sbar-legend__label i {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
.tm-sbar-legend__value {{ font-size: 20px; font-weight: 600; color: {_C['text']}; margin-top: 2px; }}

/* ---------- trạng thái rỗng ---------- */
.tm-empty2 {{ text-align: center; padding: {SPACE['lg']} {SPACE['sm']} {SPACE['sm']}; }}
.tm-empty2__title {{ font-size: {_F['card_title'][0]}; font-weight: 600; color: {_C['text']}; }}
.tm-empty2__text {{ font-size: {_F['body'][0]}; color: {_C['text_muted']}; margin-top: 4px; }}

/* ---------- header trang ---------- */
.tm-breadcrumb {{ font-size: {_F['caption'][0]}; color: {_C['text_muted']}; margin-bottom: 4px; }}
.st-key-tm_header {{ margin-bottom: 8px; }}

/* ---------- nút (vùng nội dung) ---------- */
.stMain [data-testid="stBaseButton-primary"], .stMain [data-testid="stBaseButton-primaryFormSubmit"] {{
  background: {_C['primary']} !important; border: 1px solid {_C['primary']} !important; color: #FFFFFF !important;
  border-radius: {RADIUS['button']} !important; min-height: {BUTTON_MIN_HEIGHT}; box-shadow: none !important;
  font-weight: 600; }}
.stMain [data-testid="stBaseButton-primary"]:hover, .stMain [data-testid="stBaseButton-primaryFormSubmit"]:hover {{
  background: {_C['primary_hover']} !important; border-color: {_C['primary_hover']} !important; filter: none; }}
.stMain [data-testid="stBaseButton-primary"]:disabled {{ background: #CBD5E1 !important; border-color: #CBD5E1 !important; }}
.stMain [data-testid="stBaseButton-secondary"], .stMain [data-testid="stBaseButton-secondaryFormSubmit"],
.stMain [data-testid="stPopoverButton"] {{ background: #FFFFFF !important; border: 1px solid {_C['border_strong']} !important;
  border-radius: {RADIUS['button']} !important; min-height: {BUTTON_MIN_HEIGHT}; color: {_C['text']} !important;
  box-shadow: none !important; }}
.stMain [data-testid="stBaseButton-secondary"]:hover {{ border-color: {_C['primary']} !important; color: {_C['primary']} !important; }}
.stMain [data-testid="stBaseButton-secondary"] p, .stMain [data-testid="stBaseButton-primary"] p {{ font-size: 15px; }}
[data-baseweb="select"] > div, [data-baseweb="input"], .stTextInput input, .stTextArea textarea {{ border-radius: {RADIUS['button']} !important; }}

/* ---------- SIDEBAR ---------- */
section[data-testid="stSidebar"] {{ background: {_C['sidebar_bg']} !important; width: {SIDEBAR_WIDTH} !important;
  min-width: {SIDEBAR_WIDTH} !important; max-width: {SIDEBAR_WIDTH} !important; border-right: none !important; }}
section[data-testid="stSidebar"] > div {{ background: {_C['sidebar_bg']} !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarHeader"] {{ display: none !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {{ padding: 16px 16px 16px !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlock"] {{
  min-height: calc(100vh - 32px); gap: 4px; }}
section[data-testid="stSidebar"] :is(p, span, label, div, a, svg) {{ color: {_C['sidebar_text']}; }}
section[data-testid="stSidebar"] [data-testid="stIconMaterial"] {{ color: {_C['sidebar_text']} !important; }}
section[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {{ gap: 4px; }}
/* Ẩn nút thu gọn/mở mặc định của Streamlit (1.67: stSidebarCollapseButton, stExpandSidebarButton). */
[data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"], [data-testid="collapsedControl"],
[data-testid="stSidebarCollapsedControl"] {{ display: none !important; }}

.tm-sb-brand {{ display: flex; align-items: center; gap: 10px; color: #FFFFFF; font-weight: 700; font-size: 18px;
  white-space: nowrap; }}
.tm-sb-brand__logo {{ width: 36px; height: 36px; border-radius: 8px; background: #FFFFFF; color: {_C['sidebar_bg']};
  display: grid; place-items: center; font-weight: 700; font-size: 15px; flex: none; }}
.tm-sb-brand__logo, .tm-sb-brand__logo * {{ color: {_C['sidebar_bg']} !important; }}
.tm-sb-group {{ font-size: 13px; text-transform: uppercase; letter-spacing: 0.06em; color: {_C['sidebar_group']} !important;
  font-weight: 600; padding: 20px 12px 8px; line-height: 18px; }}
.tm-sb-divider {{ height: 1px; background: {_C['sidebar_divider']}; margin: 12px 0; }}

/* Mục điều hướng: container key nav_<id> (class st-key-nav_<id>) — chỉ áp trong sidebar. */
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"] {{
  min-height: 44px; padding: 0 12px; border-radius: 8px; gap: 12px; align-items: center; background: transparent;
  transition: background 0.12s ease; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"]:hover {{
  background: {_C['sidebar_hover']} !important; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"] p {{ font-size: 16px !important;
  color: #FFFFFF !important; font-weight: 500; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] {{ position: relative; gap: 0 !important; }}
.tm-sb-item--active {{ display: flex; align-items: center; gap: 12px; min-height: 44px; padding: 0 12px; border-radius: 8px;
  background: {_C['sidebar_active_bg']}; font-size: 16px; font-weight: 600; height: 44px; box-sizing: border-box;
  margin: 2px 0 4px; }}
section[data-testid="stSidebar"] .tm-sb-item--active, section[data-testid="stSidebar"] .tm-sb-item--active * {{
  color: {_C['sidebar_active_text']} !important; }}
.tm-sb-item__icon {{ font-family: 'Material Symbols Rounded' !important; font-size: 22px; line-height: 1;
  -webkit-font-feature-settings: 'liga'; font-feature-settings: 'liga'; }}
.tm-sb-item__label {{ flex: 1; }}
.tm-sb-badge {{ min-width: 24px; height: 24px; padding: 0 7px; border-radius: 999px; background: #FFFFFF;
  font-size: 13px; font-weight: 700; display: inline-grid; place-items: center; }}
section[data-testid="stSidebar"] .tm-sb-badge {{ color: {_C['sidebar_bg']} !important; }}
section[data-testid="stSidebar"] .tm-sb-item--active .tm-sb-badge {{ background: {_C['sidebar_bg']}; color: #FFFFFF !important; }}
/* Badge nằm đè lên link (container nav_review): cột phải, giữa chiều cao. */
section[data-testid="stSidebar"] .st-key-nav_review [data-testid="stElementContainer"]:has(.tm-sb-badge--overlay) {{
  position: absolute; right: 12px; top: 10px; width: auto !important; z-index: 1; pointer-events: none; }}

/* Bộ chọn dự án trong sidebar. */
section[data-testid="stSidebar"] .st-key-tm_sb_project [data-baseweb="select"] > div {{
  background: rgba(255,255,255,0.10) !important; border: 1px solid rgba(255,255,255,0.25) !important; min-height: 48px; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project [data-baseweb="select"] * {{ color: #FFFFFF !important;
  font-size: 16px; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project label p {{ color: {_C['sidebar_group']} !important;
  font-size: 13px !important; text-transform: uppercase; letter-spacing: 0.06em; }}

/* Nút trong sidebar (☰, đăng xuất). */
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"],
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {{ min-height: 44px; border-radius: 8px;
  color: #FFFFFF !important; background: transparent; border: 1px solid transparent; }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"]:hover,
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {{ background: {_C['sidebar_hover']} !important; }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {{ border-color: rgba(255,255,255,0.25); }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] p,
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"] p {{ color: #FFFFFF !important; font-size: 15px; }}
.st-key-tm_menu_toggle [data-testid="stBaseButton-tertiary"] p, .st-key-tm_menu_open button p {{ font-size: 22px !important; }}
.st-key-tm_menu_toggle button {{ width: 44px; min-width: 44px; padding: 0 !important; justify-content: center; }}
/* Đáy sidebar: Cài đặt + thẻ người dùng. */
.st-key-tm_sb_bottom, section[data-testid="stSidebar"] [data-testid="stLayoutWrapper"]:has(> .st-key-tm_sb_bottom) {{
  margin-top: auto; }}
.tm-sb-user {{ display: flex; align-items: center; gap: 12px; padding: 8px 4px; min-width: 0; }}
.tm-sb-user__avatar {{ width: 40px; height: 40px; border-radius: 50%; background: #DBEAFE; display: grid;
  place-items: center; font-weight: 700; font-size: 15px; flex: none; }}
section[data-testid="stSidebar"] .tm-sb-user__avatar {{ color: {_C['sidebar_bg']} !important; }}
.tm-sb-user__name {{ font-weight: 600; font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.tm-sb-user__role {{ font-size: 14px; opacity: 0.85; }}
.tm-sb-user > div {{ min-width: 0; }}

/* Nút ☰ mở lại menu khi sidebar đóng: góc trái trên vùng nội dung. */
.st-key-tm_menu_open {{ position: fixed; top: 12px; left: 16px; z-index: 1000; width: auto !important; }}
.stMain .st-key-tm_menu_open [data-testid^="stBaseButton"] {{ width: 44px; min-width: 44px; min-height: 44px;
  padding: 0 !important; background: {_C['sidebar_bg']} !important; border: 1px solid {_C['sidebar_bg']} !important;
  color: #FFFFFF !important; }}
.stMain .st-key-tm_menu_open [data-testid^="stBaseButton"]:hover {{ background: {_C['primary_hover']} !important; }}
.stMain .st-key-tm_menu_open [data-testid^="stBaseButton"] p {{ color: #FFFFFF !important; font-size: 22px !important; }}
@media (max-width: 767px) {{
  [data-testid="stMainBlockContainer"] {{ padding: 16px 12px 32px !important; }}
  .stMain [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap !important; gap: 12px !important; }}
  .stMain [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex: 1 1 100% !important; min-width: 100% !important; width: 100% !important; }}
  .st-key-tm_header [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex: 1 1 100% !important; min-width: 100% !important; }}
  .tm-table-wrap {{ overflow-x: auto !important; -webkit-overflow-scrolling: touch; }}
}}
"""


CLOSED_SIDEBAR_CSS = 'section[data-testid="stSidebar"]{display:none !important;}'


def inject_theme() -> None:
    """Nạp CSS: component cũ + theme mới. Gọi một lần ở đầu mỗi lần chạy app."""
    from ui.views.theme import CSS
    # CSS cũ dùng rem nhỏ (0.72–0.86rem): nâng mọi cỡ chữ lên tối thiểu 13px (0.875rem với gốc 15px).
    LEGACY_CSS = re.sub(r'font-size:\s*([\d.]+)rem',
                        lambda m: f'font-size: {max(float(m.group(1)), MIN_REM)}rem', CSS)
    # Gộp thành MỘT dòng: Markdown kết thúc khối HTML tại dòng trống, nên CSS nhiều dòng sẽ bị in ra như chữ.
    css = ' '.join(line.strip() for line in f'{LEGACY_CSS}{_css()}'.splitlines() if line.strip())
    st.markdown(f'<style>{css}</style>', unsafe_allow_html=True)
