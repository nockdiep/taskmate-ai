"""Design system TaskMate AI — tokens + CSS toàn cục (nguồn chuẩn: ảnh Dashboard reference).

Mọi màn hình dùng chung một bộ token này (sidebar, header, card, badge, button, spacing, radius, shadow).
`ui/.streamlit/config.toml` giữ phần theme của Streamlit (màu primary, font, sidebar) khớp với các token dưới đây.
"""
from __future__ import annotations

import streamlit as st

# ----------------------------------------------------------------------------- tokens

COLORS = {
    # nền & chữ
    'navy': '#171936',            # tiêu đề, số liệu
    'text': '#2A2D4A',            # nội dung
    'muted': '#6B7090',           # chú thích
    'subtle': '#9095B0',
    'bg': '#F7F8FC',              # nền main
    'surface': '#FFFFFF',
    'border': '#E8EAF3',
    'divider': '#EEF0F6',
    # thương hiệu
    'indigo': '#5145D9',
    'indigo_2': '#6D56F0',
    'purple': '#8B5CF6',
    'link': '#4F46E5',
    # sidebar
    'sidebar_top': '#1F1E52',
    'sidebar_bottom': '#141434',
    'sidebar_text': '#E6E7F7',
    # trạng thái
    'blue': '#2F6BF2', 'blue_bg': '#EAF1FF',
    'violet': '#7C4DEB', 'violet_bg': '#F1EBFF',
    'orange': '#F08A12', 'orange_bg': '#FFF3E4',
    'green': '#1FA45B', 'green_bg': '#E7F7EE',
    'red': '#E5484D', 'red_bg': '#FDECEC',
    'gray': '#6B7090', 'gray_bg': '#EEF0F5',
}

RADIUS = {'sm': '8px', 'md': '12px', 'lg': '18px', 'pill': '999px'}
SHADOW = {
    'card': '0 4px 18px rgba(23, 25, 54, 0.05)',
    'raised': '0 10px 28px rgba(23, 25, 54, 0.08)',
    'brand': '0 8px 20px rgba(81, 69, 217, 0.32)',
}
SPACE = {'xs': '4px', 'sm': '8px', 'md': '16px', 'lg': '24px', 'xl': '32px'}

# Màu biểu đồ trạng thái Work Item — theo ảnh reference (xanh đậm / tím / xanh nhạt / xám).
CHART = ['#2F5BEA', '#8B5CF6', '#8FCBF7', '#C4B5FD', '#DADDE6', '#F5A524', '#1FA45B']

FONT_STACK = ("'Be Vietnam Pro', 'Inter', sans-serif")

# ----------------------------------------------------------------------------- CSS

_C = COLORS
CSS = f"""
:root {{
  --tm-navy: {_C['navy']}; --tm-text: {_C['text']}; --tm-muted: {_C['muted']}; --tm-subtle: {_C['subtle']};
  --tm-bg: {_C['bg']}; --tm-surface: {_C['surface']}; --tm-border: {_C['border']}; --tm-divider: {_C['divider']};
  --tm-indigo: {_C['indigo']}; --tm-indigo-2: {_C['indigo_2']}; --tm-purple: {_C['purple']}; --tm-link: {_C['link']};
  --tm-radius-sm: {RADIUS['sm']}; --tm-radius-md: {RADIUS['md']}; --tm-radius-lg: {RADIUS['lg']};
  --tm-shadow-card: {SHADOW['card']}; --tm-shadow-raised: {SHADOW['raised']}; --tm-shadow-brand: {SHADOW['brand']};
  --tm-font: {FONT_STACK};
}}

/* ---------- khung app ---------- */
.stApp, [data-testid="stAppViewContainer"] {{ background: var(--tm-bg); }}
[data-testid="stHeader"] {{ background: transparent; }}
[data-testid="stMainBlockContainer"] {{ padding: 2rem 2.4rem 3rem; max-width: 1480px; }}
/* Typography đồng bộ (đăng nhập + toàn app): một font family, cỡ chữ và line-height cơ sở cho mọi chữ.
   Icon Material và code giữ font riêng. */
.stApp {{ font-family: var(--tm-font); font-size: 14px; line-height: 1.55; font-weight: 400; }}
/* Chỉ phần tử chữ — KHÔNG áp lên span/div chung vì icon Material của Streamlit là span chứa tên ligature. */
.stApp :is(p, li, label, input, textarea, td, th, dt, dd, h1, h2, h3, h4, h5) {{ font-family: var(--tm-font); }}
.stApp .tm-mi {{ font-family: 'Material Symbols Rounded' !important; }}
.stApp :is(code, pre, kbd, [data-testid="stCode"] *, [data-testid="stJson"] *) {{
  font-family: 'Source Code Pro', ui-monospace, SFMono-Regular, Consolas, monospace !important; }}
.stApp p, .stApp li {{ color: var(--tm-text); line-height: 1.6; }}
.stApp [data-testid="stMarkdownContainer"] p {{ font-size: 14px; }}
.stApp label p {{ font-weight: 400; font-size: 14px; }}
[data-testid="stSidebar"] :is(p, label),
.stApp :is(button, input, textarea, select),
table.tm-table {{ font-size: 14px !important; }}
[data-testid="stHeaderActionElements"] {{ display: none; }}
h1 {{ font-size: 22px !important; font-weight: 700 !important; color: var(--tm-navy) !important;
      letter-spacing: -0.02em; padding: 0 0 0.2rem !important; line-height: 1.25 !important; }}
h2, h3, h4 {{ color: var(--tm-navy) !important; letter-spacing: -0.01em; font-weight: 700 !important; }}
h3 {{ font-size: 1.15rem !important; }}
h4 {{ font-size: 1.02rem !important; }}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {{ color: var(--tm-muted) !important; font-size: 12px !important; }}
code {{ color: #4338CA !important; background: #EEF0FF !important; border-radius: 6px; padding: 0.05rem 0.35rem; }}

/* ---------- sidebar ---------- */
[data-testid="stSidebar"] {{
  background: linear-gradient(180deg, {_C['sidebar_top']} 0%, #1A1A47 55%, {_C['sidebar_bottom']} 100%) !important;
  border-right: none; }}
[data-testid="stSidebar"] > div {{ background: transparent; }}
[data-testid="stSidebarHeader"] {{ height: 0.6rem; padding: 0.4rem 1rem 0; min-height: 0; }}
[data-testid="stSidebarUserContent"] {{ padding: 0.4rem 1.05rem 1.6rem; }}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {{ gap: 0.35rem; }}
[data-testid="stSidebar"] p, [data-testid="stSidebar"] span, [data-testid="stSidebar"] label {{ color: {_C['sidebar_text']}; }}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"],
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p {{ color: #A9ABCF !important; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] {{
  padding: 0.72rem 1rem; border-radius: 12px; gap: 0.95rem; margin: 0.1rem 0; transition: background 0.15s ease; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"]:hover {{ background: rgba(255, 255, 255, 0.07); }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] p {{ font-size: 1.02rem; font-weight: 500;
  color: {_C['sidebar_text']} !important; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] span[data-testid="stIconMaterial"] {{
  color: #FFFFFF !important; font-size: 1.4rem; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {{
  background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.14); color: #FFFFFF;
  border-radius: 10px; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {{
  background: rgba(255, 255, 255, 0.12); border-color: rgba(255, 255, 255, 0.28); color: #FFFFFF; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] p {{ color: #FFFFFF !important; white-space: nowrap;
  font-size: 0.9rem; }}

.tm-brand {{ display: flex; align-items: center; gap: 0.85rem; padding: 0.2rem 0.35rem 1.4rem; }}
.tm-brand__logo {{ width: 50px; height: 50px; border-radius: 14px; flex: none; display: grid; place-items: center;
  background: linear-gradient(135deg, #8B6CFF 0%, #6E4DF2 45%, #B266FF 100%); box-shadow: 0 8px 22px rgba(124, 92, 255, 0.45); }}
.tm-brand__name {{ color: #FFFFFF; font-weight: 800; font-size: 1.32rem; letter-spacing: -0.02em; line-height: 1.15;
  white-space: nowrap; }}
.tm-brand__tag {{ display: inline-block; margin-top: 0.3rem; padding: 0.12rem 0.6rem; border-radius: 8px;
  background: rgba(255, 255, 255, 0.1); color: #CFD0EE; font-size: 0.8rem; font-weight: 500; }}
.tm-nav-active {{ display: flex; align-items: center; gap: 0.95rem; padding: 0.72rem 1rem; margin: 0.15rem 0 0.5rem;
  border-radius: 12px; color: #FFFFFF; font-weight: 600; font-size: 1.02rem;
  background: linear-gradient(90deg, #5B4BEA 0%, #6F58F2 100%); box-shadow: var(--tm-shadow-brand); }}
.tm-mi {{ font-family: 'Material Symbols Rounded'; font-weight: normal; font-style: normal; font-size: 1.4rem;
  line-height: 1; letter-spacing: normal; text-transform: none; white-space: nowrap; direction: ltr;
  -webkit-font-feature-settings: 'liga'; font-feature-settings: 'liga'; -webkit-font-smoothing: antialiased; }}
.tm-side-sep {{ height: 1px; background: rgba(255, 255, 255, 0.08); margin: 1rem 0.2rem; }}
.tm-side-user {{ display: flex; align-items: center; gap: 0.7rem; padding: 0.7rem 0.8rem; border-radius: 12px;
  background: rgba(255, 255, 255, 0.05); margin-bottom: 0.55rem; min-width: 0; overflow: hidden; }}
.tm-side-user__text {{ min-width: 0; flex: 1; }}
.tm-side-user__name, .tm-side-user__meta {{ white-space: normal; overflow-wrap: anywhere; }}
.tm-side-user__name {{ color: #FFFFFF; font-weight: 600; font-size: 0.93rem; line-height: 1.3; }}
.tm-side-user__meta {{ color: #A9ABCF; font-size: 0.78rem; line-height: 1.4; }}
.st-key-tm_nav_parent [data-testid="stPageLink-NavLink"] {{
  background: linear-gradient(90deg, #5B4BEA 0%, #6F58F2 100%); box-shadow: var(--tm-shadow-brand); }}
.st-key-tm_nav_parent [data-testid="stPageLink-NavLink"] p {{ font-weight: 600; color: #FFFFFF !important; }}
.tm-demo-box {{ margin-top: 1.2rem; padding: 0.95rem 1rem; border-radius: 14px;
  background: rgba(255, 255, 255, 0.07); border: 1px solid rgba(255, 255, 255, 0.08); }}
.tm-demo-box__title {{ display: flex; align-items: center; gap: 0.5rem; color: #FFFFFF; font-weight: 600; font-size: 0.95rem; }}
.tm-demo-box__body {{ color: #B9BBDD; font-size: 0.84rem; line-height: 1.5; margin-top: 0.35rem; }}

/* ---------- header góc phải ---------- */
[data-testid="stPopoverButton"] {{ background: #FFFFFF; border: 1px solid var(--tm-border); border-radius: 12px;
  box-shadow: var(--tm-shadow-card); min-height: 2.9rem; padding: 0.4rem 1rem; }}
[data-testid="stPopoverButton"] p {{ font-weight: 500; color: var(--tm-navy) !important; }}
.tm-user-chip {{ display: flex; align-items: center; gap: 0.7rem; justify-content: flex-end; min-height: 2.9rem; }}
.tm-avatar {{ position: relative; width: 42px; height: 42px; border-radius: 50%; display: grid; place-items: center;
  background: #EEF0FB; color: var(--tm-indigo); flex: none; }}
.tm-avatar::after {{ content: ''; position: absolute; right: 1px; bottom: 1px; width: 10px; height: 10px; border-radius: 50%;
  background: #22C55E; border: 2px solid #FFFFFF; }}
.tm-user-chip > div {{ min-width: 0; }}
.tm-user-chip__name {{ font-weight: 600; color: var(--tm-navy); font-size: 1rem; line-height: 1.2; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }}
.tm-user-chip__role {{ color: var(--tm-muted); font-size: 0.78rem; }}
.tm-subtitle {{ color: #5B6178; font-size: 1.02rem; margin: -0.2rem 0 0.4rem; }}

/* ---------- card ---------- */
[class*="st-key-tmcard"] {{ background: var(--tm-surface) !important; border: 1px solid var(--tm-border) !important;
  border-radius: var(--tm-radius-lg) !important; box-shadow: var(--tm-shadow-card); padding: 1.2rem 1.35rem !important;
  min-width: 0; overflow-wrap: anywhere; }}
/* Chống tràn: badge/tên/ID dài không vượt khỏi card. */
.tm-badge {{ max-width: 100%; overflow: hidden; text-overflow: ellipsis; }}
.tm-card-title {{ min-width: 0; overflow-wrap: anywhere; }}
.tm-card-head {{ flex-wrap: wrap; }}
/* Trang chi tiết đề xuất và khu vực chat dùng TOÀN BỘ vùng nội dung chính (không giới hạn bề rộng). */
.st-key-tm_prop_body, .st-key-tm_ws_main {{ width: 100%; }}
.tm-prop-title {{ font-size: 1.45rem; font-weight: 800; color: var(--tm-navy); letter-spacing: -0.01em; line-height: 1.3;
  margin: 0.6rem 0 0.8rem; overflow-wrap: anywhere; }}
.tm-section-label {{ font-size: 11px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase;
  color: var(--tm-muted); margin: 0.9rem 0 0.4rem; }}
.tm-sum {{ display: flex; gap: 0.8rem; align-items: center; min-width: 0; padding-bottom: 0.35rem; }}
.tm-proposal__meta {{ row-gap: 0.35rem; }}
.tm-sum__icon {{ width: 38px; height: 38px; border-radius: 12px; display: grid; place-items: center; flex: none;
  background: #F1EBFF; color: #7C4DEB; }}
.tm-sum__body {{ min-width: 0; flex: 1; }}
.tm-sum__title {{ font-weight: 600; color: var(--tm-navy); line-height: 1.4; margin-bottom: 0.3rem; overflow-wrap: anywhere; }}
[data-testid="stForm"] {{ background: var(--tm-surface); border: 1px solid var(--tm-border); border-radius: 14px;
  padding: 1rem 1.1rem; }}
[data-testid="stExpander"] details {{ background: var(--tm-surface); border: 1px solid var(--tm-border) !important;
  border-radius: 14px !important; }}
[data-testid="stExpander"] summary p {{ font-weight: 600; color: var(--tm-navy) !important; }}
[data-testid="stMetric"] {{ background: var(--tm-surface); border: 1px solid var(--tm-border); border-radius: 16px;
  padding: 0.8rem 1rem; box-shadow: var(--tm-shadow-card); }}
[data-testid="stMetricLabel"] p {{ color: var(--tm-muted) !important; font-weight: 600; }}
[data-testid="stMetricValue"] {{ color: var(--tm-navy); font-weight: 800; }}
[data-testid="stDataFrame"] {{ border: 1px solid var(--tm-border); border-radius: 12px; overflow: hidden; }}
[data-testid="stAlertContainer"] {{ border-radius: 12px; }}
[data-testid="stChatMessage"] {{ background: var(--tm-surface); border: 1px solid var(--tm-divider); border-radius: 16px;
  padding: 0.85rem 1rem; }}
[data-testid="stChatInput"] {{ border-radius: 14px; }}
.st-key-tm_ws_main [data-testid="stChatMessage"] p {{ font-size: 14px; line-height: 1.5; overflow-wrap: anywhere; }}
.st-key-tm_ws_main [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {{
  width: fit-content; max-width: 90%; margin-inline-start: auto; background: #EEF0FF; }}
.st-key-tm_ws_main {{ max-width: 1080px; margin-inline: auto; }}
.st-key-tm_ws_main [data-testid="stChatMessage"] {{ box-shadow: none; border-color: #E3E6F0; }}
.stMain button:focus-visible, [data-testid="stSidebar"] a:focus-visible {{
  outline: 2px solid var(--tm-indigo); outline-offset: 3px; }}

/* ---------- button ---------- */
[data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"] {{
  background: linear-gradient(90deg, var(--tm-indigo) 0%, #7357F0 100%); border: none; border-radius: 10px;
  color: #FFFFFF; font-weight: 600; box-shadow: 0 6px 16px rgba(81, 69, 217, 0.26); }}
[data-testid="stBaseButton-primary"] p, [data-testid="stBaseButton-primaryFormSubmit"] p,
[data-testid="stBaseButton-primary"] [data-testid="stIconMaterial"] {{ color: #FFFFFF !important; }}
[data-testid="stBaseButton-primary"]:disabled p, [data-testid="stBaseButton-primaryFormSubmit"]:disabled p {{
  color: #8A8EA8 !important; }}
[data-testid="stBaseButton-primary"]:hover, [data-testid="stBaseButton-primaryFormSubmit"]:hover {{
  filter: brightness(1.06); color: #FFFFFF; }}
[data-testid="stBaseButton-primary"]:disabled, [data-testid="stBaseButton-primaryFormSubmit"]:disabled {{
  background: #D9DBEA; box-shadow: none; color: #8A8EA8; }}
.stMain [data-testid="stBaseButton-secondary"], .stMain [data-testid="stBaseButton-secondaryFormSubmit"] {{
  border-radius: 10px; border: 1px solid #DADDEB; background: #FFFFFF; color: var(--tm-navy); font-weight: 500; }}
.stMain [data-testid="stBaseButton-secondary"]:hover, .stMain [data-testid="stBaseButton-secondaryFormSubmit"]:hover {{
  border-color: var(--tm-indigo); color: var(--tm-indigo); }}
.stMain [data-testid="stPageLink-NavLink"] p {{ color: var(--tm-link) !important; font-weight: 600; font-size: 0.92rem; }}
.stMain [data-testid="stPageLink-NavLink"] {{ justify-content: flex-end; }}
.stMain [data-testid="stPageLink-NavLink"] [data-testid="stIconMaterial"] {{ display: none; }}
.tm-header-gap {{ height: 0.9rem; }}

/* ---------- tabs ---------- */
[data-testid="stTabs"] [role="tablist"] {{ gap: 1.4rem; border-bottom: 1px solid var(--tm-border); }}
[data-testid="stTabs"] [role="tab"] p {{ font-weight: 600; color: var(--tm-muted); font-size: 0.95rem; }}
[data-testid="stTabs"] [role="tab"][aria-selected="true"] p {{ color: var(--tm-indigo); }}

/* ---------- component HTML (ui_kit) ---------- */
.tm-card-head {{ display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; margin-bottom: 0.35rem; }}
.tm-card-title {{ display: flex; align-items: center; gap: 0.6rem; font-size: 16px; font-weight: 600; color: var(--tm-navy); }}
.tm-card-title svg {{ color: #3F4468; }}
.tm-card-sub {{ color: var(--tm-muted); font-size: 0.85rem; margin: 0 0 0.6rem; }}

.tm-kpi {{ position: relative; overflow: hidden; border-radius: var(--tm-radius-lg); border: 1px solid var(--tm-border);
  padding: 1.15rem 1.25rem 1.1rem; box-shadow: var(--tm-shadow-card); min-height: 168px; }}
.tm-kpi--blue {{ background: linear-gradient(135deg, #F1F5FF 0%, #FFFFFF 70%); }}
.tm-kpi--violet {{ background: linear-gradient(135deg, #F6F1FF 0%, #FFFFFF 70%); }}
.tm-kpi--orange {{ background: linear-gradient(135deg, #FFF6EB 0%, #FFFFFF 70%); }}
.tm-kpi--green {{ background: linear-gradient(135deg, #EEFAF3 0%, #FFFFFF 70%); }}
.tm-kpi__head {{ display: flex; align-items: center; gap: 0.7rem; font-weight: 600; color: var(--tm-navy); font-size: 14px; }}
.tm-kpi__icon {{ width: 40px; height: 40px; border-radius: 12px; display: grid; place-items: center; flex: none; }}
.tm-kpi__value {{ font-size: 28px; font-weight: 700; color: var(--tm-navy); letter-spacing: -0.02em;
  margin: 0.65rem 0 0.15rem; line-height: 1.1; }}
.tm-kpi__meta {{ color: var(--tm-muted); font-size: 0.84rem; line-height: 1.45; }}
.tm-kpi__meta b {{ font-weight: 600; }}
.tm-kpi__bar {{ height: 6px; border-radius: 99px; background: rgba(23, 25, 54, 0.06); margin-top: 0.75rem; overflow: hidden; }}
.tm-kpi__bar > span {{ display: block; height: 100%; border-radius: 99px; }}

.tm-badge {{ display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.16rem 0.6rem; border-radius: 8px;
  font-size: 11px; font-weight: 600; letter-spacing: 0.01em; line-height: 1.5; white-space: nowrap; }}
.tm-badge--blue {{ background: {_C['blue_bg']}; color: #2E5BD8; }}
.tm-badge--violet {{ background: {_C['violet_bg']}; color: #6D3FE0; }}
.tm-badge--orange {{ background: {_C['orange_bg']}; color: #C56A00; }}
.tm-badge--green {{ background: {_C['green_bg']}; color: #178A4C; }}
.tm-badge--red {{ background: {_C['red_bg']}; color: #C93338; }}
.tm-badge--gray {{ background: {_C['gray_bg']}; color: #5C6180; }}
.tm-badge--indigo {{ background: #ECEBFF; color: var(--tm-indigo); }}
.tm-dot {{ width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }}

.tm-table-wrap {{ width: 100%; overflow-x: auto; }}
table.tm-table {{ width: 100%; border-collapse: separate; border-spacing: 0; font-size: 0.92rem; border: none;
  margin: 0; display: table; }}
table.tm-table th, table.tm-table td {{ border: none; }}
table.tm-table thead th {{ background: #F6F7FB; color: #4A4F6E; font-weight: 600; text-align: left; font-size: 0.84rem;
  padding: 0.65rem 0.85rem; border-bottom: 1px solid var(--tm-divider); white-space: nowrap; }}
table.tm-table thead th:first-child {{ border-top-left-radius: 10px; }}
table.tm-table thead th:last-child {{ border-top-right-radius: 10px; }}
table.tm-table td {{ padding: 0.72rem 0.85rem; border-bottom: 1px solid var(--tm-divider); color: var(--tm-text);
  vertical-align: middle; }}
table.tm-table tr:last-child td {{ border-bottom: none; }}
table.tm-table tbody tr:hover td {{ background: #FAFAFE; }}
.tm-cell-title {{ font-weight: 500; color: var(--tm-navy); min-width: 200px; }}
.tm-table-wrap table.tm-table {{ min-width: 620px; }}
.tm-cell-muted {{ color: var(--tm-muted); font-size: 0.84rem; }}
.tm-cell-icon {{ display: inline-flex; align-items: center; gap: 0.4rem; color: var(--tm-muted); white-space: nowrap; }}

.tm-donut-wrap {{ display: flex; align-items: center; gap: 2.2rem; flex-wrap: wrap; padding: 0.4rem 0.2rem 0.2rem; }}
.tm-donut {{ flex: none; }}
.tm-legend {{ flex: 1; min-width: 240px; }}
.tm-legend__row {{ display: grid; grid-template-columns: 18px 1fr 48px 52px; align-items: center; gap: 0.4rem;
  padding: 0.62rem 0; border-bottom: 1px solid var(--tm-divider); font-size: 0.95rem; }}
.tm-legend__row:last-child {{ border-bottom: none; }}
.tm-legend__dot {{ width: 12px; height: 12px; border-radius: 50%; }}
.tm-legend__name {{ color: var(--tm-text); }}
.tm-legend__n {{ text-align: right; font-weight: 600; color: var(--tm-navy); }}
.tm-legend__pct {{ text-align: right; color: var(--tm-muted); }}

.tm-timeline {{ position: relative; padding: 0.2rem 0; }}
.tm-tl-item {{ position: relative; display: grid; grid-template-columns: 44px 1fr; gap: 0.9rem; padding: 0.55rem 0 0.95rem; }}
.tm-tl-item:not(:last-child)::before {{ content: ''; position: absolute; left: 21px; top: 52px; bottom: -4px; width: 2px;
  background: #E7E8F3; }}
.tm-tl-icon {{ width: 42px; height: 42px; border-radius: 50%; display: grid; place-items: center; }}
.tm-tl-title {{ color: var(--tm-navy); font-weight: 500; font-size: 0.96rem; line-height: 1.4; }}
.tm-tl-meta {{ color: var(--tm-muted); font-size: 0.82rem; margin-top: 0.15rem; }}

.tm-empty {{ text-align: center; padding: 1.6rem 1rem; color: var(--tm-muted); font-size: 0.92rem; }}
.tm-empty b {{ display: block; color: var(--tm-navy); font-size: 1rem; margin-bottom: 0.2rem; }}
.tm-note {{ display: flex; gap: 0.6rem; align-items: flex-start; padding: 0.75rem 0.9rem; border-radius: 12px;
  font-size: 0.88rem; line-height: 1.5; }}
.tm-note--info {{ background: #F1F3FF; color: #3A3F8F; }}
.tm-note--warn {{ background: #FFF6E9; color: #8A5300; }}
.tm-note--error {{ background: #FDEEEE; color: #A3292E; }}
.tm-note--ok {{ background: #EAF8F0; color: #146C3E; }}

.tm-steps {{ display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }}
.tm-step {{ display: inline-flex; align-items: center; gap: 0.4rem; padding: 0.35rem 0.7rem; border-radius: 10px;
  font-size: 0.82rem; font-weight: 600; border: 1px solid var(--tm-border); background: #FFFFFF; color: var(--tm-muted); }}
.tm-step--done {{ background: #EAF8F0; border-color: #CBEBD8; color: #178A4C; }}
.tm-step--wait {{ background: #FFF6E9; border-color: #F6DDB8; color: #B26200; }}
.tm-step--fail {{ background: #FDEEEE; border-color: #F5CACC; color: #C93338; }}
.tm-step--skip {{ background: #F6F7FB; color: #9095B0; }}
.tm-step-arrow {{ color: #B9BCD3; font-size: 0.9rem; }}

.tm-kv {{ display: grid; grid-template-columns: minmax(110px, max-content) minmax(0, 1fr); gap: 0.45rem 1rem; font-size: 0.9rem; }}
.tm-kv dt {{ color: var(--tm-muted); }}
.tm-kv dd {{ margin: 0; color: var(--tm-navy); font-weight: 500; word-break: break-word; }}

.tm-cand {{ border: 1px solid var(--tm-border); border-radius: 14px; padding: 0.85rem 1rem; background: #FFFFFF;
  min-width: 0; overflow-wrap: anywhere; }}
.tm-cand-list {{ display: flex; flex-direction: column; gap: 0.6rem; margin-top: 0.6rem; }}
.tm-cand__head {{ display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; flex-wrap: wrap; }}
.tm-cand__name {{ font-weight: 700; color: var(--tm-navy); min-width: 0; }}
.tm-cand__why {{ color: var(--tm-text); font-size: 0.88rem; margin: 0.45rem 0; line-height: 1.5; }}
.tm-cand__ev {{ color: var(--tm-muted); font-size: 0.8rem; line-height: 1.5; }}

.tm-proposal {{ display: flex; gap: 0.8rem; align-items: flex-start; padding: 0.75rem 0; border-bottom: 1px solid var(--tm-divider); }}
.tm-proposal:last-child {{ border-bottom: none; }}
.tm-proposal__title {{ font-weight: 600; color: var(--tm-navy); line-height: 1.35; }}
.tm-proposal__meta {{ color: var(--tm-muted); font-size: 0.8rem; margin-top: 0.25rem; display: flex; gap: 0.4rem; flex-wrap: wrap; align-items: center; }}

.tm-status-row {{ display: flex; flex-wrap: wrap; gap: 0.5rem 1.4rem; font-size: 0.9rem; color: var(--tm-muted); }}
.tm-status-row b {{ color: var(--tm-navy); font-weight: 600; }}

/* ---------- KPI card tương tác: nút thật phủ toàn card (bấm chuột / Tab + Enter) ---------- */
[class*="st-key-tm_kpi_card_"] {{ position: relative; gap: 0 !important; }}
[class*="st-key-tm_kpi_card_"] [data-testid="stElementContainer"]:has([data-testid="stButton"]) {{
  position: absolute; inset: 0; margin: 0; z-index: 2; }}
[class*="st-key-tm_kpi_card_"] [data-testid="stButton"],
[class*="st-key-tm_kpi_card_"] [data-testid="stButton"] button {{ width: 100%; height: 100%; }}
[class*="st-key-tm_kpi_card_"] [data-testid="stButton"] button {{ opacity: 0; cursor: pointer; border: 0; }}
[class*="st-key-tm_kpi_card_"] .tm-kpi {{ transition: box-shadow .15s ease, transform .15s ease, border-color .15s; }}
[class*="st-key-tm_kpi_card_"]:hover .tm-kpi {{ box-shadow: 0 8px 22px rgba(47,91,234,.14); transform: translateY(-2px);
  border-color: #C7D2FE; }}
[class*="st-key-tm_kpi_card_"]:has(button:focus-visible) .tm-kpi {{ outline: 2px solid #2F5BEA; outline-offset: 2px; }}
[class*="st-key-tm_kpi_card_"] .tm-kpi__head::after {{ content: '→'; margin-left: auto; color: #9095B0; font-weight: 600; }}

/* ---------- responsive ---------- */
@media (max-width: 1200px) {{
  [data-testid="stMainBlockContainer"] {{ padding: 1.6rem 1.5rem 2.5rem; }}
  [class*="st-key-tm_stack"] > div > [data-testid="stHorizontalBlock"],
  [class*="st-key-tm_stack"] [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  [class*="st-key-tm_stack"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"],
  [class*="st-key-tm_stack"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex: 1 1 100% !important; min-width: 100% !important; }}
  .st-key-tm_header [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  .st-key-tm_header [data-testid="stColumn"]:first-child {{ flex: 1 1 100% !important; min-width: 100% !important; }}
  .st-key-tm_kpi_row [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  .st-key-tm_kpi_row [data-testid="stColumn"] {{ flex: 1 1 calc(50% - 1rem) !important; min-width: calc(50% - 1rem) !important; }}
  .tm-kpi__value {{ font-size: 28px; }}
}}
@media (max-width: 768px) {{
  [data-testid="stMainBlockContainer"] {{ padding: 1.1rem 0.9rem 2rem; }}
  h1 {{ font-size: 1.45rem !important; }}
  .st-key-tm_kpi_row [data-testid="stColumn"] {{ flex: 1 1 100% !important; min-width: 100% !important; }}
  .tm-donut-wrap {{ justify-content: center; gap: 1rem; }}
  .tm-kv {{ grid-template-columns: 1fr; }}
  .tm-user-chip {{ justify-content: flex-start; }}
}}
"""


def inject_css() -> None:
    """Nạp CSS toàn cục một lần mỗi lần chạy script. st.html chỉ chứa <style> → không chiếm chỗ trên trang."""
    st.html(f'<style>{CSS}</style>')
